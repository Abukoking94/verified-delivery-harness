from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class StateStore:
    """Thread- and multi-process-safe SQLite WAL store shared by the harness and blue-green apps."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=30000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            try:
                yield conn
            finally:
                conn.close()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    client_name TEXT NOT NULL,
                    request_text TEXT NOT NULL,
                    virtual_now TEXT NOT NULL,
                    world_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    stage TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    release_version TEXT NOT NULL DEFAULT '',
                    submit_response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS products (
                    product_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    client_name TEXT NOT NULL,
                    world_json TEXT NOT NULL,
                    active_version TEXT NOT NULL DEFAULT '',
                    active_port INTEGER NOT NULL DEFAULT 0,
                    tool_schemas_json TEXT NOT NULL DEFAULT '{}',
                    policy_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS deliveries (
                    request_id TEXT PRIMARY KEY,
                    product_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    virtual_now TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    served_by_version TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS webhook_dedup (
                    dedup_key TEXT PRIMARY KEY,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_approvals (
                    approval_id TEXT PRIMARY KEY,
                    product_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    action_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    decision TEXT NOT NULL DEFAULT '',
                    decided_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS action_ledger (
                    idempotency_key TEXT PRIMARY KEY,
                    product_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS stage_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    harness TEXT NOT NULL,
                    model TEXT NOT NULL,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    duration_s REAL NOT NULL DEFAULT 0.0,
                    outcome TEXT NOT NULL,
                    commit_sha TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT ''
                );
                """
            )

    # --- Webhook / Message Deduplication ---

    def get_dedup(self, dedup_key: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT response_json FROM webhook_dedup WHERE dedup_key = ?", (dedup_key,)
            ).fetchone()
            return json.loads(row["response_json"]) if row else None

    def put_dedup(self, dedup_key: str, response: dict[str, Any]) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO webhook_dedup(dedup_key, response_json, created_at) VALUES (?, ?, ?)",
                (dedup_key, json.dumps(response), now_iso()),
            )

    # --- Orders ---

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if row:
                return dict(row)
            # Also match run-scoped keys "<run_id>:<order_id>" (returning the most recent run's order)
            row2 = conn.execute(
                "SELECT * FROM orders WHERE order_id LIKE ? ORDER BY created_at DESC LIMIT 1",
                (f"%:{order_id}",),
            ).fetchone()
            return dict(row2) if row2 else None

    def upsert_order(
        self,
        *,
        order_id: str,
        run_id: str,
        kind: str,
        product_id: str,
        client_name: str,
        request_text: str,
        virtual_now: str,
        world: dict[str, Any],
        state: str,
        submit_response: dict[str, Any],
        stage: str = "",
        note: str = "",
        release_version: str = "",
    ) -> None:
        ts = now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO orders(
                    order_id, run_id, kind, product_id, client_name, request_text, virtual_now,
                    world_json, state, stage, note, release_version, submit_response_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO NOTHING
                """,
                (
                    order_id,
                    run_id,
                    kind,
                    product_id,
                    client_name,
                    request_text,
                    virtual_now,
                    json.dumps(world),
                    state,
                    stage,
                    note,
                    release_version,
                    json.dumps(submit_response),
                    ts,
                    ts,
                ),
            )

    def update_order_status(
        self,
        order_id: str,
        *,
        state: str,
        stage: str | None = None,
        note: str | None = None,
        release_version: str | None = None,
    ) -> None:
        fields = ["state = ?", "updated_at = ?"]
        vals: list[Any] = [state, now_iso()]
        if stage is not None:
            fields.append("stage = ?")
            vals.append(stage)
        if note is not None:
            fields.append("note = ?")
            vals.append(note)
        if release_version is not None:
            fields.append("release_version = ?")
            vals.append(release_version)
        vals.append(order_id)
        with self._conn() as conn:
            cur = conn.execute(f"UPDATE orders SET {', '.join(fields)} WHERE order_id = ?", vals)
            if cur.rowcount == 0:
                vals[-1] = f"%:{order_id}"
                conn.execute(
                    f"UPDATE orders SET {', '.join(fields)} WHERE order_id = (SELECT order_id FROM orders WHERE order_id LIKE ? ORDER BY created_at DESC LIMIT 1)",
                    vals,
                )

    # --- Products ---

    def upsert_product(
        self,
        *,
        product_id: str,
        run_id: str,
        client_name: str,
        world: dict[str, Any],
        active_version: str = "",
        active_port: int = 0,
        tool_schemas: dict[str, Any] | None = None,
        policy: dict[str, Any] | None = None,
    ) -> None:
        existing = self.get_product(product_id)
        ts = now_iso()
        if existing is None:
            with self._conn() as conn:
                conn.execute(
                    """
                    INSERT INTO products(
                        product_id, run_id, client_name, world_json, active_version,
                        active_port, tool_schemas_json, policy_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        product_id,
                        run_id,
                        client_name,
                        json.dumps(world),
                        active_version,
                        active_port,
                        json.dumps(tool_schemas or {}),
                        json.dumps(policy or {}),
                        ts,
                    ),
                )
        else:
            with self._conn() as conn:
                conn.execute(
                    """
                    UPDATE products
                    SET run_id = ?, client_name = ?, world_json = ?,
                        active_version = COALESCE(NULLIF(?, ''), active_version),
                        active_port = CASE WHEN ? > 0 THEN ? ELSE active_port END,
                        tool_schemas_json = CASE WHEN ? IS NOT NULL THEN ? ELSE tool_schemas_json END,
                        policy_json = CASE WHEN ? IS NOT NULL THEN ? ELSE policy_json END,
                        updated_at = ?
                    WHERE product_id = ?
                    """,
                    (
                        run_id,
                        client_name,
                        json.dumps(world),
                        active_version,
                        active_port,
                        active_port,
                        json.dumps(tool_schemas) if tool_schemas is not None else None,
                        json.dumps(tool_schemas) if tool_schemas is not None else "{}",
                        json.dumps(policy) if policy is not None else None,
                        json.dumps(policy) if policy is not None else "{}",
                        ts,
                        product_id,
                    ),
                )

    def get_product(self, product_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM products WHERE product_id = ?", (product_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_product_by_run_id(self, run_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM products WHERE run_id = ? ORDER BY updated_at DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_latest_product(self) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM products ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def set_active_deployment(self, product_id: str, version: str, port: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE products SET active_version = ?, active_port = ?, updated_at = ? WHERE product_id = ?",
                (version, port, now_iso(), product_id),
            )

    # --- Deliveries ---

    def get_delivery(self, request_id: str, product_id: str = "") -> dict[str, Any] | None:
        scoped = f"{product_id}:{request_id}" if product_id else request_id
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM deliveries WHERE request_id = ?", (scoped,)
            ).fetchone()
            if row:
                return dict(row)
            if product_id:
                row2 = conn.execute(
                    "SELECT * FROM deliveries WHERE request_id = ? AND product_id = ?",
                    (request_id, product_id),
                ).fetchone()
                return dict(row2) if row2 else None
            return None

    def save_delivery(
        self,
        *,
        request_id: str,
        product_id: str,
        kind: str,
        virtual_now: str,
        payload: dict[str, Any],
        response: dict[str, Any],
        latency_ms: int,
    ) -> None:
        scoped = f"{product_id}:{request_id}" if product_id else request_id
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO deliveries(
                    request_id, product_id, kind, virtual_now, payload_json,
                    status, served_by_version, summary, response_json, latency_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scoped,
                    product_id,
                    kind,
                    virtual_now,
                    json.dumps(payload),
                    response.get("status", "handled"),
                    response.get("served_by_version", ""),
                    response.get("summary", "")[:2000],
                    json.dumps(response),
                    latency_ms,
                    now_iso(),
                ),
            )

    # --- Pending Approvals & Action Idempotency ---

    def save_pending_approval(
        self,
        *,
        approval_id: str,
        product_id: str,
        ticket_id: str,
        order_id: str,
        action: dict[str, Any],
    ) -> None:
        ts = now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO pending_approvals(
                    approval_id, product_id, ticket_id, order_id, action_json,
                    status, decision, decided_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', '', '', ?, ?)
                """,
                (approval_id, product_id, ticket_id, order_id, json.dumps(action), ts, ts),
            )

    def get_pending_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM pending_approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_pending_approval_by_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM pending_approvals WHERE ticket_id = ? ORDER BY created_at DESC LIMIT 1",
                (ticket_id,),
            ).fetchone()
            return dict(row) if row else None

    def claim_approval_resolution(
        self, approval_id: str, decision: str, decided_by: str
    ) -> bool:
        """Atomically transition pending -> processing so duplicate approval.decided webhooks never run twice."""
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'processing', decision = ?, decided_by = ?, updated_at = ?
                WHERE approval_id = ? AND status = 'pending'
                """,
                (decision, decided_by, now_iso(), approval_id),
            )
            return cur.rowcount == 1

    def finish_approval_resolution(self, approval_id: str, status: str = "completed") -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE pending_approvals SET status = ?, updated_at = ? WHERE approval_id = ?",
                (status, now_iso(), approval_id),
            )

    def get_action(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT result_json FROM action_ledger WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return json.loads(row["result_json"]) if row else None

    def save_action(
        self, idempotency_key: str, product_id: str, action_type: str, result: dict[str, Any]
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO action_ledger(idempotency_key, product_id, action_type, result_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (idempotency_key, product_id, action_type, json.dumps(result), now_iso()),
            )

    # --- Stage Ledger ---

    def record_stage(
        self,
        *,
        run_id: str,
        product_id: str,
        order_id: str,
        version: str,
        stage: str,
        harness: str,
        model: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
        duration_s: float = 0.0,
        outcome: str = "ok",
        commit_sha: str = "",
        note: str = "",
        ledger_file: Path | None = None,
    ) -> dict[str, Any]:
        entry = {
            "timestamp": now_iso(),
            "run_id": run_id,
            "product_id": product_id,
            "order_id": order_id,
            "version": version,
            "stage": stage,
            "harness": harness,
            "model": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost_usd": round(cost_usd, 6),
            "duration_s": round(duration_s, 3),
            "outcome": outcome,
            "commit_sha": commit_sha,
            "note": note,
        }
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO stage_ledger(
                    timestamp, run_id, product_id, order_id, version, stage,
                    harness, model, prompt_tokens, completion_tokens, cost_usd,
                    duration_s, outcome, commit_sha, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["timestamp"],
                    run_id,
                    product_id,
                    order_id,
                    version,
                    stage,
                    harness,
                    model,
                    prompt_tokens,
                    completion_tokens,
                    entry["cost_usd"],
                    entry["duration_s"],
                    outcome,
                    commit_sha,
                    note,
                ),
            )
        if ledger_file is not None:
            ledger_file.parent.mkdir(parents=True, exist_ok=True)
            with ledger_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry
