from __future__ import annotations

import base64
import hashlib
import hmac
import time


def _decode_secret(secret: str) -> bytes:
    raw = secret.strip()
    if raw.startswith("whsec_"):
        b64 = raw[len("whsec_") :]
        # Pad base64 if needed
        pad = (-len(b64)) % 4
        return base64.b64decode(b64 + ("=" * pad))
    return raw.encode("utf-8")


def sign_standard_webhook(secret: str, webhook_id: str, timestamp: int | str, raw_body: bytes) -> str:
    key = _decode_secret(secret)
    msg = f"{webhook_id}.{timestamp}.".encode("utf-8") + raw_body
    digest = hmac.new(key, msg, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode("ascii")


def verify_standard_webhook(
    *,
    secret: str,
    webhook_id: str,
    timestamp_str: str,
    signature_header: str,
    raw_body: bytes,
    tolerance_seconds: int = 300,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    if not webhook_id or not timestamp_str or not signature_header:
        return False, "missing_headers"
    try:
        ts = int(timestamp_str)
    except ValueError:
        return False, "invalid_timestamp"
    current = time.time() if now_ts is None else now_ts
    if abs(current - ts) > tolerance_seconds:
        return False, "timestamp_out_of_tolerance"

    expected = sign_standard_webhook(secret, webhook_id, ts, raw_body)
    # Standard Webhooks allows space-separated multiple signatures (e.g. during secret rotation)
    candidates = [s.strip() for s in signature_header.split(" ") if s.strip()]
    for cand in candidates:
        if hmac.compare_digest(cand, expected):
            return True, "ok"
    return False, "invalid_signature"
