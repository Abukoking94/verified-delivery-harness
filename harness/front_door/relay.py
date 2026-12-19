from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from harness.config import HarnessConfig
from harness.front_door.core import FrontDoorCore
from harness.mcp_client import AsyncMCPClient

logger = logging.getLogger("harness.relay")


def _sanitize_output(obj: Any) -> dict[str, Any]:
    """Ensure relay reply output is a JSON object <= 60 KiB with no NUL bytes."""
    if not isinstance(obj, dict):
        obj = {"result": obj}
    raw = json.dumps(obj, ensure_ascii=False).replace("\x00", "")
    if len(raw.encode("utf-8")) > 60_000:
        if "summary" in obj and isinstance(obj["summary"], str):
            obj["summary"] = obj["summary"][:1500]
        raw = json.dumps(obj, ensure_ascii=False).replace("\x00", "")
    return json.loads(raw)


def _extract_call_tool_and_args(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Defensively extract tool name & arguments from relay call item shapes."""
    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    req = item.get("request") if isinstance(item.get("request"), dict) else {}
    tool = (
        item.get("tool")
        or item.get("tool_name")
        or item.get("name")
        or payload.get("tool")
        or payload.get("tool_name")
        or payload.get("name")
        or req.get("tool")
        or req.get("name")
        or ""
    )
    args = (
        item.get("arguments")
        if isinstance(item.get("arguments"), dict)
        else item.get("input")
        if isinstance(item.get("input"), dict)
        else item.get("args")
        if isinstance(item.get("args"), dict)
        else payload.get("arguments")
        if isinstance(payload.get("arguments"), dict)
        else payload.get("input")
        if isinstance(payload.get("input"), dict)
        else req.get("arguments")
        if isinstance(req.get("arguments"), dict)
        else payload
    )
    return str(tool), dict(args or {})


def _extract_webhook_event(item: dict[str, Any]) -> dict[str, Any]:
    for key in ("args", "payload", "body", "event"):
        val = item.get(key)
        if isinstance(val, dict):
            if "type" in val or "data" in val:
                return val
            # Nested wrapper like {"event": {"type": ..., "data": ...}} or {"body": ...}
            for sub in ("event", "payload", "body"):
                sv = val.get(sub)
                if isinstance(sv, dict) and ("type" in sv or "data" in sv):
                    return sv
        if isinstance(val, str):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, dict) and ("type" in parsed or "data" in parsed):
                    return parsed
            except Exception:
                pass
    return item


class RelayRunner:
    """Connects outbound to Sim Hours /api/mcp/relay and dispatches inbox items concurrently."""

    def __init__(
        self,
        config: HarnessConfig,
        core: FrontDoorCore,
        *,
        concurrency: int = 3,
        wait_s: int = 20,
    ):
        self.config = config
        self.core = core
        self.concurrency = max(1, min(4, concurrency))
        self.wait_s = max(1, min(25, wait_s))
        self._stop = asyncio.Event()
        self._inflight: set[asyncio.Task[Any]] = set()
        self._seen_first_items = 0

    def stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        if not self.config.relay_key or "REPLACE_WITH" in self.config.relay_key:
            raise RuntimeError(
                "SIMHOURS_RELAY_KEY is missing in week2-harness/.env. "
                "Register a Relay endpoint in Sim Hours (My agents -> Endpoints) and set SIMHOURS_RELAY_KEY."
            )

        logger.info("Connecting to Sim Hours Relay at %s", self.config.relay_url)
        # Verify relay connection and print available relay tools (with retry on transient network timeout)
        for attempt in range(1, 6):
            probe_client = AsyncMCPClient(
                self.config.relay_url,
                self.config.relay_key,
                client_name=self.config.harness_name,
                client_version=self.config.harness_version,
                timeout_s=20.0,
            )
            try:
                tools = await probe_client.list_tools()
                logger.info("Relay connected! Tools: %s", [t.get("name") for t in tools])
                break
            except Exception as e:
                logger.warning("Relay startup probe attempt %d/5 failed: %s", attempt, e)
                await asyncio.sleep(min(2.0 * attempt, 6.0))
            finally:
                await probe_client.close()

        workers = [
            asyncio.create_task(self._poll_worker(idx)) for idx in range(self.concurrency)
        ]
        try:
            await asyncio.gather(*workers)
        except asyncio.CancelledError:
            pass
        finally:
            for w in workers:
                if not w.done():
                    w.cancel()
            if self._inflight:
                await asyncio.gather(*self._inflight, return_exceptions=True)

    async def _poll_worker(self, worker_idx: int) -> None:
        client = AsyncMCPClient(
            self.config.relay_url,
            self.config.relay_key,
            client_name=f"{self.config.harness_name}-w{worker_idx}",
            client_version=self.config.harness_version,
            timeout_s=self.wait_s + 20.0,
            max_retries=2,
        )
        try:
            while not self._stop.is_set():
                try:
                    res = await client.call_tool(
                        "endpoint_inbox_next",
                        {"wait_s": self.wait_s},
                        timeout_s=self.wait_s + 15.0,
                        retries=1,
                    )
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.warning("Relay worker %d poll error: %s", worker_idx, e)
                    await asyncio.sleep(2.0)
                    continue

                item = res.get("item") if isinstance(res, dict) else None
                if not item or not isinstance(item, dict):
                    continue

                message_id = str(item.get("message_id") or item.get("id") or "")
                if not message_id:
                    logger.warning("Relay item missing message_id: %s", item)
                    continue

                # Immediately ack so item isn't re-offered after 30s
                try:
                    ack_res = await client.call_tool(
                        "endpoint_inbox_ack", {"message_id": message_id}, retries=1
                    )
                    if isinstance(ack_res, dict) and ack_res.get("acked") is False:
                        logger.info("Item %s already claimed by another worker", message_id)
                        continue
                except Exception as e:
                    logger.warning("Failed to ack message_id=%s: %s", message_id, e)
                    continue

                task = asyncio.create_task(self._process_and_reply(client, message_id, item))
                self._inflight.add(task)
                task.add_done_callback(self._inflight.discard)
        finally:
            await client.close()

    async def _process_and_reply(
        self, client: AsyncMCPClient, message_id: str, item: dict[str, Any]
    ) -> None:
        kind = str(item.get("kind") or "call").lower()
        if self._seen_first_items < 10:
            self._seen_first_items += 1
            logger.info(
                "Relay item #%d message_id=%s kind=%s keys=%s",
                self._seen_first_items,
                message_id,
                kind,
                sorted(item.keys()),
            )
        else:
            logger.info("Relay item message_id=%s kind=%s", message_id, kind)

        # Deduplicate on relay message_id as well
        dedup_key = f"relay_msg:{message_id}"
        cached = self.core.store.get_dedup(dedup_key)
        if cached is not None:
            await self._send_reply(client, message_id, output=cached)
            return

        headers = item.get("headers") if isinstance(item.get("headers"), dict) else {}
        webhook_id = (
            item.get("webhook_id")
            or headers.get("webhook-id")
            or headers.get("Webhook-Id")
            or None
        )
        run_id = item.get("run_id") or None
        product_id = item.get("product_id") or None

        try:
            if kind in ("health", "probe"):
                output = self.core.describe()
                if kind == "probe":
                    output = {"ok": True, **output}
            elif kind == "webhook":
                event = _extract_webhook_event(item)
                logger.info(
                    "Relay webhook message_id=%s type=%s data=%s",
                    message_id,
                    event.get("type"),
                    str(event.get("data"))[:240],
                )
                output = await self.core.handle_webhook(
                    event,
                    webhook_id=str(webhook_id) if webhook_id else None,
                    run_id=str(run_id) if run_id else None,
                    product_id=str(product_id) if product_id else None,
                )
            elif kind == "call":
                tool, args = _extract_call_tool_and_args(item)
                logger.info("Relay call tool=%s arg_keys=%s", tool, sorted(args.keys()))
                if tool == "describe":
                    output = self.core.describe()
                elif tool == "submit_order":
                    output = await self.core.submit_order(
                        args, webhook_id=str(webhook_id) if webhook_id else None
                    )
                elif tool == "order_status":
                    output = self.core.order_status(args)
                elif tool == "deliver":
                    output = await self.core.deliver(
                        args, webhook_id=str(webhook_id) if webhook_id else None
                    )
                else:
                    await self._send_reply(
                        client,
                        message_id,
                        error={"code": "unknown_tool", "message": f"Unknown tool: {tool}"},
                    )
                    return
            else:
                await self._send_reply(
                    client,
                    message_id,
                    error={"code": "unknown_kind", "message": f"Unknown relay kind: {kind}"},
                )
                return

            clean = _sanitize_output(output)
            self.core.store.put_dedup(dedup_key, clean)
            await self._send_reply(client, message_id, output=clean)
        except Exception as e:
            logger.exception("Error handling relay message_id=%s kind=%s: %s", message_id, kind, e)
            await self._send_reply(
                client,
                message_id,
                error={"code": "internal_error", "message": str(e)[:500]},
            )

    async def _send_reply(
        self,
        client: AsyncMCPClient,
        message_id: str,
        *,
        output: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
    ) -> None:
        args: dict[str, Any] = {"message_id": message_id}
        if error is not None:
            args["error"] = error
        else:
            args["output"] = output if output is not None else {}
        try:
            res = await client.call_tool("endpoint_reply", args, retries=3)
            logger.debug("endpoint_reply(%s) -> %s", message_id, res)
        except Exception as e:
            logger.error("Failed endpoint_reply(%s): %s", message_id, e)
