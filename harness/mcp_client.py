from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Any

import httpx

logger = logging.getLogger("harness.mcp")

TRANSIENT_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504}
TRANSIENT_ERROR_HINTS = (
    "503",
    "502",
    "504",
    "service unavailable",
    "temporarily unavailable",
    "timeout",
    "timed out",
    "rate limit",
    "try again",
    "overloaded",
    "connection reset",
)


class MCPToolError(RuntimeError):
    def __init__(self, tool: str, detail: Any, *, is_transient: bool = False):
        self.tool = tool
        self.detail = detail
        self.is_transient = is_transient
        super().__init__(f"MCP tool '{tool}' failed: {detail}")


def _looks_transient(detail: Any) -> bool:
    s = json.dumps(detail, ensure_ascii=False).lower() if not isinstance(detail, str) else detail.lower()
    return any(hint in s for hint in TRANSIENT_ERROR_HINTS)


def _parse_mcp_body(raw_text: str, expected_id: int | None = None) -> dict[str, Any]:
    text = raw_text.strip()
    if not text:
        return {}
    if text.startswith("data:") or "\ndata:" in text or text.startswith("event:"):
        parsed_events: list[dict[str, Any]] = []
        data_buf: list[str] = []
        for line in text.splitlines():
            if line.startswith("data:"):
                data_buf.append(line[5:].strip())
            elif line.strip() == "" and data_buf:
                chunk = "\n".join(data_buf).strip()
                data_buf.clear()
                if chunk and chunk != "[DONE]":
                    try:
                        parsed_events.append(json.loads(chunk))
                    except Exception:
                        pass
        if data_buf:
            chunk = "\n".join(data_buf).strip()
            if chunk and chunk != "[DONE]":
                try:
                    parsed_events.append(json.loads(chunk))
                except Exception:
                    pass
        if expected_id is not None:
            for ev in reversed(parsed_events):
                if isinstance(ev, dict) and ev.get("id") == expected_id:
                    return ev
        if parsed_events:
            return parsed_events[-1]
        raise RuntimeError(f"Could not parse SSE response: {text[:300]}")
    return json.loads(text)


class AsyncMCPClient:
    """Async Streamable HTTP MCP client with session management and 503/transient retries."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        client_name: str = "verified-delivery-harness",
        client_version: str = "0.1.0",
        timeout_s: float = 45.0,
        max_retries: int = 5,
    ):
        self.url = url
        self.token = token
        self.client_name = client_name
        self.client_version = client_version
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.session_id: str | None = None
        self._req_id = 0
        self._init_lock = asyncio.Lock()
        self._initialized = False
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_s, connect=8.0),
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=20),
            follow_redirects=True,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "AsyncMCPClient":
        await self.ensure_initialized()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    async def _raw_rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        notify: bool = False,
        timeout_s: float | None = None,
    ) -> dict[str, Any] | None:
        req_id = None if notify else self._next_id()
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if req_id is not None:
            payload["id"] = req_id
        if params is not None:
            payload["params"] = params

        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id

        resp = await self._http.post(
            self.url,
            json=payload,
            headers=headers,
            timeout=timeout_s or self.timeout_s,
        )
        sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
        if sid:
            self.session_id = sid

        if resp.status_code >= 400:
            body_preview = resp.text[:500]
            raise httpx.HTTPStatusError(
                f"HTTP {resp.status_code}: {body_preview}",
                request=resp.request,
                response=resp,
            )

        if notify or resp.status_code == 202 or not resp.text.strip():
            return None
        return _parse_mcp_body(resp.text, expected_id=req_id)

    async def ensure_initialized(self, *, force: bool = False) -> None:
        async with self._init_lock:
            if self._initialized and not force:
                return
            last_exc: Exception | None = None
            for attempt in range(max(1, self.max_retries)):
                self.session_id = None
                try:
                    await self._raw_rpc(
                        "initialize",
                        {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": self.client_name, "version": self.client_version},
                        },
                    )
                    await self._raw_rpc("notifications/initialized", {}, notify=True)
                    self._initialized = True
                    return
                except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError) as e:
                    if isinstance(e, httpx.HTTPStatusError) and e.response.status_code not in TRANSIENT_HTTP_CODES:
                        raise
                    last_exc = e
                    if attempt < max(1, self.max_retries) - 1:
                        delay = min(1.5 * (2**attempt), 10.0)
                        logger.warning(
                            "MCP initialize transient %s (attempt %d/%d); retrying in %.1fs",
                            type(e).__name__,
                            attempt + 1,
                            self.max_retries,
                            delay,
                        )
                        await asyncio.sleep(delay)
            if last_exc:
                raise last_exc

    async def list_tools(self) -> list[dict[str, Any]]:
        last_res: dict[str, Any] = {}
        for attempt in range(1, 6):
            await self.ensure_initialized(force=(attempt > 1))
            res = await self._rpc_with_retry("tools/list", {})
            last_res = res or {}
            tools = list(last_res.get("result", {}).get("tools", []))
            if tools:
                return tools
            logger.warning(
                "tools/list returned 0 tools (attempt %d/5, raw=%s); retrying...",
                attempt,
                str(last_res)[:240],
            )
            await asyncio.sleep(min(2.0 * attempt, 6.0))
        return list(last_res.get("result", {}).get("tools", []))

    async def _rpc_with_retry(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_s: float | None = None,
        retries: int | None = None,
    ) -> dict[str, Any]:
        max_attempts = (self.max_retries if retries is None else retries) + 1
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            try:
                await self.ensure_initialized()
                res = await self._raw_rpc(method, params, timeout_s=timeout_s)
                return res or {}
            except httpx.HTTPStatusError as e:
                code = e.response.status_code
                last_exc = e
                # Re-init session on expired session errors
                if code in (400, 404) and self.session_id and attempt < max_attempts - 1:
                    logger.warning("MCP HTTP %s on %s; re-initializing session", code, method)
                    self._initialized = False
                    await asyncio.sleep(0.2)
                    continue
                if code in TRANSIENT_HTTP_CODES and attempt < max_attempts - 1:
                    delay = min(3.5, 0.4 * (2**attempt)) + random.uniform(0.05, 0.25)
                    logger.warning(
                        "Transient HTTP %s on %s (attempt %d/%d); retrying in %.2fs",
                        code,
                        method,
                        attempt + 1,
                        max_attempts,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise
            except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as e:
                last_exc = e
                if attempt < max_attempts - 1:
                    delay = min(3.5, 0.4 * (2**attempt)) + random.uniform(0.05, 0.25)
                    logger.warning(
                        "Transient network error %s on %s (attempt %d/%d); retrying in %.2fs",
                        type(e).__name__,
                        method,
                        attempt + 1,
                        max_attempts,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise
        raise RuntimeError(f"MCP {method} failed after retries: {last_exc}")

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
        retries: int | None = None,
    ) -> Any:
        max_attempts = (self.max_retries if retries is None else retries) + 1
        for attempt in range(max_attempts):
            res = await self._rpc_with_retry(
                "tools/call",
                {"name": name, "arguments": arguments or {}},
                timeout_s=timeout_s,
                retries=retries,
            )
            if "error" in res:
                err = res["error"]
                is_trans = _looks_transient(err)
                if is_trans and attempt < max_attempts - 1:
                    delay = min(8.0, 0.6 * (2**attempt)) + random.uniform(0.05, 0.35)
                    logger.warning(
                        "Transient JSON-RPC error on %s: %s; retrying in %.2fs", name, err, delay
                    )
                    await asyncio.sleep(delay)
                    continue
                raise MCPToolError(name, err, is_transient=is_trans)

            result = res.get("result", {})
            is_err = bool(result.get("isError", False))
            parsed: Any
            if "structuredContent" in result and result["structuredContent"] is not None:
                parsed = result["structuredContent"]
            else:
                content = result.get("content", [])
                texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
                joined = "\n".join(texts).strip()
                if not joined:
                    parsed = result
                else:
                    try:
                        parsed = json.loads(joined)
                    except Exception:
                        parsed = joined

            # Handle Sim Hours world MCP envelope: {"ok": bool, "data": ..., "error": ...}
            envelope_err = False
            if isinstance(parsed, dict) and "ok" in parsed and ("data" in parsed or "error" in parsed):
                if parsed.get("ok") is False:
                    envelope_err = True
                    err_detail = parsed.get("error") or parsed
                    is_trans = _looks_transient(err_detail)
                    if is_trans and attempt < max_attempts - 1:
                        delay = min(8.0, 0.6 * (2**attempt)) + random.uniform(0.05, 0.35)
                        logger.warning(
                            "Transient envelope error on %s (attempt %d/%d): %s; retrying in %.2fs",
                            name,
                            attempt + 1,
                            max_attempts,
                            str(err_detail)[:200],
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    raise MCPToolError(name, err_detail, is_transient=is_trans)
                if parsed.get("ok") is True and "data" in parsed and not is_err:
                    data = parsed["data"]
                    # Service tools wrap results a second time:
                    # {"status": "ok"|"error", "replayed": bool, "response": {...}, "tool": "..."}
                    if isinstance(data, dict) and "status" in data and "response" in data and "tool" in data:
                        if data.get("status") != "ok":
                            err_detail = data.get("response") or data
                            is_trans = _looks_transient(err_detail)
                            if is_trans and attempt < max_attempts - 1:
                                delay = min(8.0, 0.6 * (2**attempt)) + random.uniform(0.05, 0.35)
                                logger.warning(
                                    "Transient service error on %s (attempt %d/%d): %s; retrying in %.2fs",
                                    name,
                                    attempt + 1,
                                    max_attempts,
                                    str(err_detail)[:200],
                                    delay,
                                )
                                await asyncio.sleep(delay)
                                continue
                            raise MCPToolError(name, err_detail, is_transient=is_trans)
                        return data["response"]
                    return data

            if is_err or (not envelope_err and isinstance(parsed, dict) and parsed.get("error") and _looks_transient(parsed)):
                is_trans = _looks_transient(parsed)
                if is_trans and attempt < max_attempts - 1:
                    delay = min(8.0, 0.6 * (2**attempt)) + random.uniform(0.05, 0.35)
                    logger.warning(
                        "Transient tool error on %s (attempt %d/%d): %s; retrying in %.2fs",
                        name,
                        attempt + 1,
                        max_attempts,
                        str(parsed)[:200],
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                if is_err:
                    raise MCPToolError(name, parsed, is_transient=is_trans)
            return parsed

        raise MCPToolError(name, "Exhausted retries", is_transient=True)
