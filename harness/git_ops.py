from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from harness.config import HarnessConfig
from harness.store import now_iso

logger = logging.getLogger("harness.git_ops")


@dataclass
class RepoInfo:
    product_id: str
    local_path: Path
    remote_url: str = ""
    public_repo_url: str = ""
    github_owner: str = ""
    github_repo: str = ""


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "product").lower()).strip("-")
    return s[:48] or "product"


class GitProductManager:
    """Manages per-product Git repositories, tracked issues, commits, tags, and pushes under the harness bot identity."""

    def __init__(self, config: HarnessConfig):
        self.config = config

    def _git_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["GIT_AUTHOR_NAME"] = self.config.git_author_name
        env["GIT_AUTHOR_EMAIL"] = self.config.git_author_email
        env["GIT_COMMITTER_NAME"] = self.config.git_author_name
        env["GIT_COMMITTER_EMAIL"] = self.config.git_author_email
        env["GIT_TERMINAL_PROMPT"] = "0"
        return env

    def _run_git(self, cwd: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._git_env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
        return proc

    def _authenticated_remote(self, remote_url: str) -> str:
        if (
            self.config.github_token
            and remote_url.startswith("https://github.com/")
            and "@" not in remote_url
        ):
            return remote_url.replace("https://github.com/", f"https://x-access-token:{self.config.github_token}@github.com/", 1)
        return remote_url

    async def ensure_product_repo(self, *, product_id: str, client_name: str, run_id: str) -> RepoInfo:
        repo_dir = self.config.products_dir / product_id
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "app").mkdir(parents=True, exist_ok=True)
        (repo_dir / ".harness" / "issues").mkdir(parents=True, exist_ok=True)

        if not (repo_dir / ".git").exists():
            self._run_git(repo_dir, ["init", "-b", "main"])
            self._run_git(repo_dir, ["config", "user.name", self.config.git_author_name])
            self._run_git(repo_dir, ["config", "user.email", self.config.git_author_email])

        remote_url = ""
        public_url = ""
        gh_owner = self.config.github_owner
        gh_repo = f"product-{_slug(client_name)}-{_slug(run_id)[:8]}"

        # Mode 1: Sandbox SIMHOURS_GIT_REMOTE
        if self.config.git_remote:
            remote_url = self.config.git_remote
            public_url = self.config.git_remote
            self._set_origin(repo_dir, remote_url)
        # Mode 2: Automated GitHub repo under harness bot token
        elif self.config.github_token:
            created = await self._ensure_github_repo(gh_repo, description=f"Autonomous product built by {self.config.harness_name} for {client_name} (run {run_id})")
            if created:
                gh_owner, gh_repo, public_url = created
                remote_url = f"{public_url}.git"
                self._set_origin(repo_dir, remote_url)

        return RepoInfo(
            product_id=product_id,
            local_path=repo_dir,
            remote_url=remote_url,
            public_repo_url=public_url,
            github_owner=gh_owner,
            github_repo=gh_repo,
        )

    def _set_origin(self, repo_dir: Path, remote_url: str) -> None:
        existing = self._run_git(repo_dir, ["remote"], check=False).stdout.splitlines()
        if "origin" in existing:
            self._run_git(repo_dir, ["remote", "set-url", "origin", remote_url])
        else:
            self._run_git(repo_dir, ["remote", "add", "origin", remote_url])

    async def _ensure_github_repo(self, repo_name: str, *, description: str) -> tuple[str, str, str] | None:
        headers = {
            "Authorization": f"Bearer {self.config.github_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                owner = self.config.github_owner
                if not owner:
                    me = await client.get("https://api.github.com/user", headers=headers)
                    if me.status_code == 200:
                        owner = str(me.json().get("login") or "")
                if not owner:
                    return None

                # Check if repo already exists
                check = await client.get(f"https://api.github.com/repos/{owner}/{repo_name}", headers=headers)
                if check.status_code == 200:
                    html_url = str(check.json().get("html_url") or f"https://github.com/{owner}/{repo_name}")
                    return owner, repo_name, html_url

                # Create repository
                create = await client.post(
                    "https://api.github.com/user/repos",
                    headers=headers,
                    json={"name": repo_name, "description": description[:300], "private": False, "auto_init": False},
                )
                if create.status_code in (200, 201):
                    data = create.json()
                    return owner, str(data.get("name") or repo_name), str(data.get("html_url") or f"https://github.com/{owner}/{repo_name}")
                logger.warning("GitHub repo creation returned %d: %s", create.status_code, create.text[:200])
        except Exception as e:
            logger.warning("GitHub repo automation skipped: %s", e)
        return None

    async def create_issue(
        self,
        repo: RepoInfo,
        *,
        title: str,
        body: str,
        labels: list[str] | None = None,
    ) -> int:
        issues_dir = repo.local_path / ".harness" / "issues"
        issues_dir.mkdir(parents=True, exist_ok=True)
        existing_nums = [
            int(m.group(1))
            for p in issues_dir.glob("issue-*.json")
            if (m := re.search(r"issue-(\d+)\.json$", p.name))
        ]
        issue_num = (max(existing_nums) + 1) if existing_nums else 1

        gh_url = ""
        if self.config.github_token and repo.github_owner and repo.github_repo:
            headers = {
                "Authorization": f"Bearer {self.config.github_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    r = await client.post(
                        f"https://api.github.com/repos/{repo.github_owner}/{repo.github_repo}/issues",
                        headers=headers,
                        json={"title": title, "body": body, "labels": labels or ["harness-automated"]},
                    )
                    if r.status_code in (200, 201):
                        data = r.json()
                        issue_num = int(data.get("number") or issue_num)
                        gh_url = str(data.get("html_url") or "")
            except Exception as e:
                logger.warning("GitHub issue create skipped: %s", e)

        issue_record = {
            "number": issue_num,
            "title": title,
            "body": body,
            "labels": labels or ["harness-automated"],
            "state": "open",
            "created_by": self.config.git_author_name,
            "created_at": now_iso(),
            "github_url": gh_url,
        }
        (issues_dir / f"issue-{issue_num}.json").write_text(
            json.dumps(issue_record, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        (issues_dir / f"issue-{issue_num}.md").write_text(
            f"# Issue #{issue_num}: {title}\n\n"
            f"- **Created By:** `{self.config.git_author_name}`\n"
            f"- **Created At:** `{issue_record['created_at']}`\n"
            f"- **State:** `open`\n\n{body}\n",
            encoding="utf-8",
        )
        return issue_num

    async def close_issue(self, repo: RepoInfo, *, issue_num: int, commit_sha: str, note: str) -> None:
        issues_dir = repo.local_path / ".harness" / "issues"
        json_p = issues_dir / f"issue-{issue_num}.json"
        if json_p.exists():
            rec = json.loads(json_p.read_text(encoding="utf-8"))
            rec["state"] = "closed"
            rec["closed_at"] = now_iso()
            rec["commit_sha"] = commit_sha
            rec["resolution_note"] = note
            json_p.write_text(json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8")

        if self.config.github_token and repo.github_owner and repo.github_repo:
            headers = {
                "Authorization": f"Bearer {self.config.github_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    await client.post(
                        f"https://api.github.com/repos/{repo.github_owner}/{repo.github_repo}/issues/{issue_num}/comments",
                        headers=headers,
                        json={"body": f"Resolved by commit `{commit_sha}`.\n\n{note}"},
                    )
                    await client.patch(
                        f"https://api.github.com/repos/{repo.github_owner}/{repo.github_repo}/issues/{issue_num}",
                        headers=headers,
                        json={"state": "closed"},
                    )
            except Exception as e:
                logger.warning("GitHub issue close skipped: %s", e)

    def commit_and_push(
        self,
        repo: RepoInfo,
        *,
        version: str,
        issue_num: int,
        run_id: str,
        summary: str,
    ) -> str:
        """Stage all product files, commit under bot identity naming issue & run, tag version, and push to remote."""
        self._run_git(repo.local_path, ["add", "-A"])
        msg = f"feat(v{version}): {summary} (closes #{issue_num}, run {run_id})"
        status = self._run_git(repo.local_path, ["status", "--porcelain"]).stdout.strip()
        if status:
            self._run_git(repo.local_path, ["commit", "-m", msg])
        else:
            self._run_git(repo.local_path, ["commit", "--allow-empty", "-m", msg])

        sha = self._run_git(repo.local_path, ["rev-parse", "HEAD"]).stdout.strip()
        tag_name = f"v{version}"
        self._run_git(repo.local_path, ["tag", "-f", tag_name, sha], check=False)

        if repo.remote_url:
            push_target = self._authenticated_remote(repo.remote_url)
            try:
                res = self._run_git(repo.local_path, ["push", push_target, "HEAD:refs/heads/main", "--force-with-lease"], check=False)
                if res.returncode != 0:
                    # Fallback push (e.g. fresh bare remote in Sim Hours sandbox)
                    res2 = self._run_git(repo.local_path, ["push", "-u", push_target, "HEAD:refs/heads/main"], check=False)
                    if res2.returncode != 0:
                        logger.warning("git push main failed for %s: rc=%d", repo.product_id, res2.returncode)
                self._run_git(repo.local_path, ["push", push_target, f"refs/tags/{tag_name}", "--force"], check=False)
                logger.info("Pushed %s v%s (%s) to remote", repo.product_id, version, sha[:12])
            except subprocess.TimeoutExpired:
                logger.warning("git push timed out for %s v%s (%s); continuing with local commit", repo.product_id, version, sha[:12])
        return sha
