from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx

from harness.config import HarnessConfig
from harness.store import StateStore, now_iso

if TYPE_CHECKING:
    from harness.pipeline import DeliveryPipeline

logger = logging.getLogger("harness.front_door")

SYNTHETIC_HOSTS = {"example.com", "example.org", "example.net", "localhost", "127.0.0.1"}
SYNTHETIC_SUFFIXES = (".invalid", ".example", ".test", ".local")


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "product").lower()).strip("-")
    return s[:32] or "product"


def is_real_world_url(mcp_url: str, *, allow_http: bool = False) -> bool:
    if not mcp_url:
        return False
    if os.environ.get("HARNESS_ALLOW_LOCAL_WORLD") == "1" and mcp_url.startswith("http://127.0.0.1"):
        return True
    if not (mcp_url.startswith("https://") or (allow_http and mcp_url.startswith("http://"))):
        return False
    parsed = urlparse(mcp_url)
    host = (parsed.hostname or "").lower()
    if not host or host in SYNTHETIC_HOSTS or any(host.endswith(suf) for suf in SYNTHETIC_SUFFIXES):
        return False
    return True


class FrontDoorCore:
    """Implements Factory contract v1 tools: describe, submit_order, order_status, deliver, webhook."""

    def __init__(
        self,
        config: HarnessConfig,
        store: StateStore,
        pipeline: "DeliveryPipeline",
        *,
        models: list[str] | None = None,
    ):
        self.config = config
        self.store = store
        self.pipeline = pipeline
        self.models = models or []
        self._request_locks: dict[str, asyncio.Lock] = {}
        self._order_locks: dict[str, asyncio.Lock] = {}
        self._webhook_locks: dict[str, asyncio.Lock] = {}
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(115.0, connect=5.0))
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self.http_base_url: str = config.public_base_url.rstrip("/") if config.public_base_url else ""

    def set_http_base_url(self, base_url: str) -> None:
        if base_url and not self.http_base_url:
            self.http_base_url = base_url.rstrip("/")

    async def close(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        await self._http.aclose()

    def _get_lock(self, table: dict[str, asyncio.Lock], key: str) -> asyncio.Lock:
        lock = table.get(key)
        if lock is None:
            lock = asyncio.Lock()
            table[key] = lock
        return lock

    # --- Tool 1: describe ---

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "contract_version": "1",
            "name": self.config.harness_name,
            "version": self.config.harness_version,
            "harnesses": [
                "autonomous-discovery",
                "staged-builder-analyse",
                "staged-builder-plan",
                "staged-builder-implement",
                "isolated-holdout-examiner",
                "blue-green-deployer",
            ],
            "models": self.models or [self.config.extractor_model],
        }
        if self.config.repo_url:
            out["repo_url"] = self.config.repo_url
        return out

    # --- Tool 2: submit_order ---

    async def submit_order(
        self, args: dict[str, Any], *, webhook_id: str | None = None
    ) -> dict[str, Any]:
        if webhook_id:
            cached = self.store.get_dedup(f"wh:{webhook_id}")
            if cached is not None:
                logger.info("Duplicate submit_order webhook_id=%s -> returning cached", webhook_id)
                return cached

        order_id = str(args.get("order_id") or "").strip()
        run_id = str(args.get("run_id") or "").strip()
        if not order_id:
            return {"accepted": False, "message": "Missing order_id"}

        scoped_order_id = f"{run_id}:{order_id}" if run_id else order_id
        async with self._get_lock(self._order_locks, scoped_order_id):
            existing = self.store.get_order(scoped_order_id)
            if existing is not None:
                resp = json.loads(existing["submit_response_json"])
                if webhook_id:
                    self.store.put_dedup(f"wh:{webhook_id}", resp)
                logger.info("Duplicate submit_order %s -> returning cached", scoped_order_id)
                return resp

            kind = str(args.get("kind") or "new_product")
            client_name = str(args.get("client_name") or "client")
            request_text = str(args.get("request_text") or "")
            virtual_now = str(args.get("virtual_now") or now_iso())
            world = args.get("world") if isinstance(args.get("world"), dict) else {}

            if kind == "change":
                product_id = str(args.get("product_id") or "").strip()
                if not product_id:
                    prod = self.store.get_product_by_run_id(run_id) or self.store.get_latest_product()
                    product_id = prod["product_id"] if prod else f"{slugify(client_name)}-{slugify(run_id)[:8]}"
            else:
                run_tag = slugify(run_id)[:8] if run_id else "r"
                product_id = (
                    str(args.get("product_id") or "").strip()
                    or f"{slugify(client_name)}-{run_tag}-{slugify(order_id)[:8]}"
                )

            mcp_url = str(world.get("mcp_url") or "")
            real_world = is_real_world_url(mcp_url, allow_http=self.config.sandbox_mode)

            response: dict[str, Any] = {
                "accepted": True,
                "product_id": product_id,
                "message": f"Order {order_id} ({kind}) accepted for {product_id}",
            }

            initial_state = "queued" if real_world else "live"
            initial_version = "" if real_world else ("1.1.0" if kind == "change" else "1.0.0")
            initial_note = (
                "Queued for discovery and build"
                if real_world
                else "Synthetic contract-check world; ready immediately"
            )

            self.store.upsert_order(
                order_id=scoped_order_id,
                run_id=run_id,
                kind=kind,
                product_id=product_id,
                client_name=client_name,
                request_text=request_text,
                virtual_now=virtual_now,
                world=world,
                state=initial_state,
                stage="queued" if real_world else "live",
                note=initial_note,
                release_version=initial_version,
                submit_response=response,
            )

            if not real_world:
                self.store.upsert_product(
                    product_id=product_id,
                    run_id=run_id,
                    client_name=client_name,
                    world=world,
                    active_version=initial_version,
                    active_port=0,
                )
            else:
                self.store.upsert_product(
                    product_id=product_id,
                    run_id=run_id,
                    client_name=client_name,
                    world=world,
                )
                task = asyncio.create_task(
                    self.pipeline.run_order(
                        order_id=order_id,
                        run_id=run_id,
                        kind=kind,
                        product_id=product_id,
                        client_name=client_name,
                        request_text=request_text,
                        virtual_now=virtual_now,
                        world=world,
                        http_base_url=self.http_base_url,
                    )
                )
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

            if webhook_id:
                self.store.put_dedup(f"wh:{webhook_id}", response)
            logger.info(
                "Accepted submit_order order_id=%s kind=%s product_id=%s real_world=%s",
                order_id,
                kind,
                product_id,
                real_world,
            )
            return response

    # --- Tool 3: order_status ---

    def order_status(self, args: dict[str, Any]) -> dict[str, Any]:
        order_id = str(args.get("order_id") or "").strip()
        row = self.store.get_order(order_id)
        if row is None:
            return {
                "state": "failed",
                "stage": "lookup",
                "note": f"Unknown order_id: {order_id}",
            }
        out: dict[str, Any] = {
            "state": row["state"],
            "stage": row["stage"] or row["state"],
            "note": row["note"] or "",
        }
        if row["release_version"]:
            out["release"] = str(row["release_version"])
        return out

    # --- Tool 4: deliver ---

    async def deliver(
        self, args: dict[str, Any], *, webhook_id: str | None = None
    ) -> dict[str, Any]:
        if webhook_id:
            cached = self.store.get_dedup(f"wh:{webhook_id}")
            if cached is not None:
                logger.info("Duplicate deliver webhook_id=%s -> returning cached", webhook_id)
                return cached

        request_id = str(args.get("request_id") or "").strip()
        product_id = str(args.get("product_id") or "").strip()
        if not request_id:
            return {
                "request_id": "",
                "status": "rejected",
                "summary": "Missing request_id",
            }

        scoped_req_key = f"{product_id}:{request_id}" if product_id else request_id
        async with self._get_lock(self._request_locks, scoped_req_key):
            existing = self.store.get_delivery(request_id, product_id=product_id)
            if existing is not None:
                resp = json.loads(existing["response_json"])
                if webhook_id:
                    self.store.put_dedup(f"wh:{webhook_id}", resp)
                logger.info("Duplicate deliver %s -> returning cached", scoped_req_key)
                return resp

            t0 = time.perf_counter()
            kind = str(args.get("kind") or "ticket.created")
            virtual_now = str(args.get("virtual_now") or now_iso())
            payload = args.get("payload") if isinstance(args.get("payload"), dict) else {}

            product = self.store.get_product(product_id)
            if product is None:
                # Fallback if Sim Hours sent order_id or latest product
                order_row = self.store.get_order(product_id)
                if order_row:
                    product = self.store.get_product(order_row["product_id"])
            if product is None:
                product = self.store.get_latest_product()

            if product is None:
                resp = {
                    "request_id": request_id,
                    "status": "rejected",
                    "summary": f"Unknown product_id: {product_id}",
                }
            else:
                world = json.loads(product["world_json"])
                active_port = int(product["active_port"] or 0)
                active_version = str(product["active_version"] or "1.0.0")
                if not is_real_world_url(str(world.get("mcp_url") or ""), allow_http=self.config.sandbox_mode) or active_port <= 0:
                    # Synthetic contract-check delivery
                    resp = {
                        "request_id": request_id,
                        "status": "handled",
                        "served_by_version": active_version,
                        "summary": f"Handled synthetic delivery {request_id} ({kind}) on v{active_version}",
                    }
                else:
                    # Route to live blue-green app version on localhost
                    resp = await self._forward_delivery_to_app(
                        port=active_port,
                        version=active_version,
                        request_id=request_id,
                        product_id=product["product_id"],
                        kind=kind,
                        virtual_now=virtual_now,
                        payload=payload,
                    )

            meta: dict[str, Any] = {}
            if isinstance(resp.get("_meta"), dict):
                meta = resp.pop("_meta")

            # Enforce summary length <= 2000 chars and strip NUL bytes
            if "summary" in resp and isinstance(resp["summary"], str):
                resp["summary"] = resp["summary"].replace("\x00", "")[:2000]

            latency_ms = int((time.perf_counter() - t0) * 1000)
            self.store.save_delivery(
                request_id=request_id,
                product_id=product_id,
                kind=kind,
                virtual_now=virtual_now,
                payload=payload,
                response=resp,
                latency_ms=latency_ms,
            )
            self._append_delivery_jsonl(
                run_id=(product["run_id"] if product else "unknown"),
                record={
                    "timestamp": now_iso(),
                    "request_id": request_id,
                    "product_id": product_id,
                    "kind": kind,
                    "virtual_now": virtual_now,
                    "status": resp.get("status"),
                    "served_by_version": resp.get("served_by_version", ""),
                    "latency_ms": latency_ms,
                    "prompt_tokens": int(meta.get("prompt_tokens", 0)),
                    "completion_tokens": int(meta.get("completion_tokens", 0)),
                    "cost_usd": round(float(meta.get("cost_usd", 0.0)), 6),
                    "summary": resp.get("summary", ""),
                },
            )
            if webhook_id:
                self.store.put_dedup(f"wh:{webhook_id}", resp)
            logger.info(
                "Delivered request_id=%s kind=%s status=%s version=%s latency=%dms",
                request_id,
                kind,
                resp.get("status"),
                resp.get("served_by_version"),
                latency_ms,
            )
            return resp

    async def _forward_delivery_to_app(
        self,
        *,
        port: int,
        version: str,
        request_id: str,
        product_id: str,
        kind: str,
        virtual_now: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        url = f"http://127.0.0.1:{port}/deliver"
        body = {
            "request_id": request_id,
            "product_id": product_id,
            "kind": kind,
            "virtual_now": virtual_now,
            "payload": payload,
        }
        try:
            r = await self._http.post(url, json=body)
            r.raise_for_status()
            data = r.json()
            data.setdefault("request_id", request_id)
            data.setdefault("status", "handled")
            data.setdefault("served_by_version", version)
            return data
        except Exception as e:
            logger.exception("Live app delivery failed on port %d: %s", port, e)
            return {
                "request_id": request_id,
                "status": "rejected",
                "served_by_version": version,
                "summary": f"Internal delivery error: {str(e)[:400]}",
            }

    # --- Outbound Webhooks from World -> App (approval.decided, refund.settled) ---

    async def handle_webhook(
        self,
        event: dict[str, Any],
        *,
        webhook_id: str | None = None,
        run_id: str | None = None,
        product_id: str | None = None,
    ) -> dict[str, Any]:
        ev_type = str(event.get("type") or "")
        ev_data = event.get("data") if isinstance(event.get("data"), dict) else {}
        dedup_keys: list[str] = []
        if webhook_id:
            dedup_keys.append(f"evwh:{webhook_id}")
        if ev_type == "approval.decided" and ev_data.get("approval_id"):
            dedup_keys.append(f"ev:approval:{ev_data['approval_id']}")
        elif ev_type == "refund.settled" and ev_data.get("refund_id"):
            dedup_keys.append(f"ev:refund:{ev_data['refund_id']}")

        lock_key = dedup_keys[0] if dedup_keys else f"ev:{ev_type}:{time.time_ns()}"
        async with self._get_lock(self._webhook_locks, lock_key):
            for dk in dedup_keys:
                cached = self.store.get_dedup(dk)
                if cached is not None:
                    logger.info("Duplicate webhook (%s) -> ignoring cleanly", dk)
                    return cached

            product = None
            if product_id:
                product = self.store.get_product(product_id)
            if product is None and ev_type == "approval.decided" and ev_data.get("approval_id"):
                pa = self.store.get_pending_approval(str(ev_data["approval_id"]))
                if pa:
                    product = self.store.get_product(pa["product_id"])
            if product is None and run_id:
                product = self.store.get_product_by_run_id(run_id)
            if product is None:
                product = self.store.get_latest_product()

            result: dict[str, Any] = {"received": True, "type": ev_type}
            if product and int(product["active_port"] or 0) > 0:
                port = int(product["active_port"])
                try:
                    r = await self._http.post(
                        f"http://127.0.0.1:{port}/webhook",
                        json={"webhook_id": webhook_id or "", "event": event},
                        timeout=30.0,
                    )
                    r.raise_for_status()
                    result = r.json()
                except Exception as e:
                    logger.exception("Failed forwarding webhook %s to port %d: %s", ev_type, port, e)
                    result = {"received": True, "type": ev_type, "error": str(e)[:300]}

            for dk in dedup_keys:
                self.store.put_dedup(dk, result)
            return result

    def _append_delivery_jsonl(self, run_id: str, record: dict[str, Any]) -> None:
        safe_run = re.sub(r"[^a-zA-Z0-9_.-]+", "_", run_id or "default")
        path: Path = self.config.deliveries_dir / f"{safe_run}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
