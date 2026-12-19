from __future__ import annotations

import asyncio
import json
import logging
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from harness.config import BASE_DIR, HarnessConfig
from harness.halden_app.policy import PolicyConfig
from harness.store import StateStore

logger = logging.getLogger("harness.deployer")


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class RunningVersion:
    product_id: str
    version: str
    port: int
    process: subprocess.Popen[Any]
    log_path: Path


class BlueGreenDeployer:
    """Starts versioned app subprocesses, gates on /health, swaps active port atomically, and drains old versions."""

    def __init__(self, config: HarnessConfig, store: StateStore):
        self.config = config
        self.store = store
        self._active: dict[str, RunningVersion] = {}
        self._draining: list[RunningVersion] = []

    async def deploy_generated_version(
        self,
        *,
        product_id: str,
        version: str,
        run_id: str,
        mold_path: Path,
        schemas_path: Path,
        logic_path: Path,
        mcp_url: str,
        app_token: str,
        health_timeout_s: float = 25.0,
        drain_grace_s: float = 15.0,
    ) -> int:
        """Boot a generated product app via harness.app_shell.server, health-gate it, and swap live traffic."""
        deploy_dir = self.config.workdir / "deployments" / product_id
        deploy_dir.mkdir(parents=True, exist_ok=True)
        safe_ver = version.replace(".", "_")
        log_path = deploy_dir / f"app_{safe_ver}.log"

        port = find_free_port()
        cmd = [
            sys.executable,
            "-m",
            "harness.app_shell.server",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--product-id",
            product_id,
            "--version",
            version,
            "--run-id",
            run_id,
            "--db-path",
            str(self.config.db_path),
            "--mold-path",
            str(mold_path),
            "--schemas-path",
            str(schemas_path),
            "--logic-path",
            str(logic_path),
            "--mcp-url",
            mcp_url,
            "--app-token",
            app_token,
        ]
        return await self._launch_and_swap(
            product_id=product_id,
            version=version,
            port=port,
            cmd=cmd,
            log_path=log_path,
            health_timeout_s=health_timeout_s,
            drain_grace_s=drain_grace_s,
        )

    async def _launch_and_swap(
        self,
        *,
        product_id: str,
        version: str,
        port: int,
        cmd: list[str],
        log_path: Path,
        health_timeout_s: float,
        drain_grace_s: float,
    ) -> int:
        log_fh = log_path.open("a", encoding="utf-8")
        proc = subprocess.Popen(
            cmd,
            cwd=str(BASE_DIR),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
        )
        logger.info(
            "Started candidate app product=%s version=%s pid=%d port=%d",
            product_id,
            version,
            proc.pid,
            port,
        )

        healthy = await self._wait_for_health(port, version, proc, timeout_s=health_timeout_s)
        if not healthy:
            self._terminate_proc(proc)
            tail = ""
            if log_path.exists():
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-1000:]
            raise RuntimeError(
                f"Candidate app {product_id} v{version} failed health check on port {port}. Log tail:\n{tail}"
            )

        old = self._active.get(product_id)
        self.store.set_active_deployment(product_id, version, port)
        new_rv = RunningVersion(
            product_id=product_id,
            version=version,
            port=port,
            process=proc,
            log_path=log_path,
        )
        self._active[product_id] = new_rv
        logger.info(
            "Blue-green switch complete: product=%s active=%s (port %d)%s",
            product_id,
            version,
            port,
            f" replacing {old.version} (port {old.port})" if old else "",
        )

        if old is not None and old.process.pid != proc.pid:
            self._draining.append(old)
            asyncio.create_task(self._drain_old_version(old, grace_s=drain_grace_s))

        return port

    async def deploy_version(
        self,
        *,
        product_id: str,
        version: str,
        policy: PolicyConfig,
        mcp_url: str,
        app_token: str,
        tool_schemas: dict[str, dict[str, Any]],
        health_timeout_s: float = 25.0,
        drain_grace_s: float = 15.0,
    ) -> int:
        deploy_dir = self.config.workdir / "deployments" / product_id
        deploy_dir.mkdir(parents=True, exist_ok=True)

        safe_ver = version.replace(".", "_")
        policy_path = deploy_dir / f"policy_{safe_ver}.json"
        schemas_path = deploy_dir / "tool_schemas.json"
        log_path = deploy_dir / f"app_{safe_ver}.log"

        policy_path.write_text(json.dumps(policy.to_dict(), indent=2), encoding="utf-8")
        schemas_path.write_text(json.dumps(tool_schemas, indent=2), encoding="utf-8")

        port = find_free_port()
        cmd = [
            sys.executable,
            "-m",
            "harness.halden_app.server",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--product-id",
            product_id,
            "--version",
            version,
            "--db-path",
            str(self.config.db_path),
            "--policy-path",
            str(policy_path),
            "--mcp-url",
            mcp_url,
            "--app-token",
            app_token,
            "--schemas-path",
            str(schemas_path),
        ]

        log_fh = log_path.open("a", encoding="utf-8")
        proc = subprocess.Popen(
            cmd,
            cwd=str(BASE_DIR),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
        )
        logger.info(
            "Started candidate app product=%s version=%s pid=%d port=%d",
            product_id,
            version,
            proc.pid,
            port,
        )

        # Wait for /health gate to confirm the new version is live and healthy
        healthy = await self._wait_for_health(port, version, proc, timeout_s=health_timeout_s)
        if not healthy:
            self._terminate_proc(proc)
            tail = ""
            if log_path.exists():
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-1000:]
            raise RuntimeError(
                f"Candidate app {product_id} v{version} failed health check on port {port}. Log tail:\n{tail}"
            )

        # Atomic blue-green traffic pointer swap in SQLite
        old = self._active.get(product_id)
        self.store.set_active_deployment(product_id, version, port)
        new_rv = RunningVersion(
            product_id=product_id,
            version=version,
            port=port,
            process=proc,
            log_path=log_path,
        )
        self._active[product_id] = new_rv
        logger.info(
            "Blue-green switch complete: product=%s active=%s (port %d)%s",
            product_id,
            version,
            port,
            f" replacing {old.version} (port {old.port})" if old else "",
        )

        # Gracefully drain old version in the background so in-flight requests finish cleanly
        if old is not None and old.process.pid != proc.pid:
            self._draining.append(old)
            asyncio.create_task(self._drain_old_version(old, grace_s=drain_grace_s))

        return port

    async def _wait_for_health(
        self, port: int, expected_version: str, proc: subprocess.Popen[Any], *, timeout_s: float
    ) -> bool:
        deadline = time.monotonic() + timeout_s
        url = f"http://127.0.0.1:{port}/health"
        async with httpx.AsyncClient(timeout=2.0) as client:
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    logger.error("App subprocess exited early with code %s", proc.returncode)
                    return False
                try:
                    r = await client.get(url)
                    if r.status_code == 200:
                        body = r.json()
                        if body.get("ok") and str(body.get("version")) == expected_version:
                            return True
                except Exception:
                    pass
                await asyncio.sleep(0.25)
        return False

    async def _drain_old_version(self, old: RunningVersion, *, grace_s: float) -> None:
        try:
            await asyncio.sleep(grace_s)
            logger.info(
                "Drained old version product=%s version=%s pid=%d; terminating",
                old.product_id,
                old.version,
                old.process.pid,
            )
            self._terminate_proc(old.process)
        finally:
            if old in self._draining:
                self._draining.remove(old)

    def _terminate_proc(self, proc: subprocess.Popen[Any]) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def shutdown_all(self) -> None:
        for rv in list(self._active.values()) + list(self._draining):
            self._terminate_proc(rv.process)
        self._active.clear()
        self._draining.clear()
