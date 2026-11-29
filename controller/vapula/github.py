"""Vapula's GitHub REST API client (vap-vbnc).

Implements the same forge interface as ``vapula.gitea.Client`` so Vapula can
manage repositories, branches, pull requests, commit statuses/check runs,
labels, and merges on GitHub using a personal or fine-grained access token.
The token is sent only as a header and is scrubbed from every error message.
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode, urlsplit

from fleet import evidence, merge, project, scanner_ci
from vapula.gitea import (
    GiteaError,
    PROPOSALS_END,
    PROPOSALS_START,
    RISK_LABEL_COLORS,
    STATUS_DESCRIPTION_LIMIT,
    WORKER_EVIDENCE_END,
    WORKER_EVIDENCE_PENDING,
    WORKER_EVIDENCE_START,
    WORKFLOW_LISTINGS,
)

GITHUB_WEB_BASE = "https://github.com"
GITHUB_API_BASE = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
GITHUB_WORKFLOW_DIRS = (".github/workflows",)
_CODELOAD_HOSTS = {"codeload.github.com"}


class GitHubError(GiteaError):
    """GitHub API error. Subclasses GiteaError so existing forge error handlers catch it."""

    def __init__(self, status, detail):
        super().__init__(status, detail, forge="GitHub")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _origin(value: str):
    parts = urlsplit(value)
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    return parts.scheme, (parts.hostname or "").casefold(), port


def _derive_urls(base: str | None = None, api_base: str | None = None) -> tuple[str, str]:
    """Return (web_base, api_base) for github.com or GitHub Enterprise."""
    raw = (base or GITHUB_WEB_BASE).rstrip("/")
    parts = urlsplit(raw)
    host = (parts.hostname or "").casefold()
    if api_base:
        return raw, api_base.rstrip("/")
    if host in ("github.com", "www.github.com", "api.github.com"):
        return GITHUB_WEB_BASE, GITHUB_API_BASE
    # GitHub Enterprise Server: web at https://ghe.example.com, API at https://ghe.example.com/api/v3
    if raw.endswith("/api/v3"):
        return raw[:-7], raw
    return raw, f"{raw}/api/v3"


def _normalize_check_runs(runs: list[dict]) -> list[dict]:
    """Translate GitHub Check Runs into status dicts accepted by fleet.merge.check_state."""
    normalized = []
    for run in runs or []:
        if not isinstance(run, dict):
            continue
        status = (run.get("status") or "").lower()
        conclusion = (run.get("conclusion") or "").lower()
        if status != "completed":
            state = "pending"
        elif conclusion == "success":
            state = "success"
        elif conclusion in ("skipped", "neutral"):
            state = "skipped"
        else:
            state = "failure"
        normalized.append({"context": run.get("name") or "check", "status": state})
    return normalized


def _normalize_commit_statuses(statuses: list[dict]) -> list[dict]:
    """Translate GitHub legacy commit statuses ('state') into Gitea-shaped ('status') dicts."""
    normalized = []
    for item in statuses or []:
        if not isinstance(item, dict):
            continue
        state = (item.get("state") or item.get("status") or "").lower()
        normalized.append({"context": item.get("context") or "status", "status": state})
    return normalized


class GitHubClient:
    kind = "github"

    def __init__(self, token: str, base: str = GITHUB_WEB_BASE, *, api_base: str | None = None):
        self.base, self.api_base = _derive_urls(base, api_base)
        self.token = token

    def repo_url(self, repo: str) -> str:
        return f"{self.base}/{repo}"

    def pull_url(self, repo: str, number: int | str) -> str:
        return f"{self.base}/{repo}/pull/{number}"

    def clone_url(self, repo: str) -> str:
        return f"{self.base}/{repo}.git"

    def request(self, path: str, method: str = "GET", payload=None):
        return self._request(path, method, payload)[0]

    def _request(self, path: str, method: str = "GET", payload=None):
        return self._send(f"{self.api_base}{path}", path, method, payload, hops=1)

    def _same_api_origin(self, url: str) -> bool:
        return _origin(url) == _origin(self.api_base)

    def _send(self, url: str, path: str, method: str, payload, hops: int):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", GITHUB_API_VERSION)
        req.add_header("User-Agent", "vapula")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_unredirected_header("Authorization", f"Bearer {self.token}")

        def redirected(landed):
            if not landed or not landed.startswith(("http://", "https://")) or landed == url:
                return None
            if not self._same_api_origin(landed):
                raise GitHubError(0, f"{method} {path}: redirected to another host; not followed")
            if hops <= 0:
                raise GitHubError(0, f"{method} {path}: redirected more than once; not followed")
            return self._send(landed, path, method, payload, hops - 1)

        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read().decode()
                landed = resp.geturl() if hasattr(resp, "geturl") else None
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode(errors="replace")
            finally:
                exc.close()
            again = redirected(exc.geturl() if hasattr(exc, "geturl") else None)
            if again is not None:
                return again
            if self.token:
                detail = detail.replace(self.token, "[redacted]")
            detail = detail[:300]
            raise GitHubError(exc.code, f"{method} {path}: {detail}") from None
        except urllib.error.URLError as exc:
            raise GitHubError(0, f"{method} {path}: {exc.reason}") from None
        again = redirected(landed)
        if again is not None:
            return again
        return (json.loads(body) if body else None), landed

    def open_commit_archive(self, repo: str, commit: str):
        """Open the gzip tarball of an already authorized repository and validated commit ID.

        GitHub responds with a 302 to a signed codeload.github.com URL; we follow only
        codeload.github.com or the same API origin and never forward the Authorization
        header to a different host.
        """
        owner, name = (quote(part, safe="") for part in repo.split("/"))
        url = f"{self.api_base}/repos/{owner}/{name}/tarball/{quote(commit, safe='')}"
        req = urllib.request.Request(url)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", GITHUB_API_VERSION)
        req.add_header("User-Agent", "vapula")
        if self.token:
            req.add_unredirected_header("Authorization", f"Bearer {self.token}")
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            return opener.open(req, timeout=30)
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location") if exc.headers else None
            code = exc.code
            exc.close()
            if code in (301, 302, 303, 307, 308) and location:
                target_parts = urlsplit(location)
                target_host = (target_parts.hostname or "").casefold()
                if target_parts.scheme == "https" and (
                    target_host in _CODELOAD_HOSTS or self._same_api_origin(location)
                ):
                    follow = urllib.request.Request(location)
                    follow.add_header("User-Agent", "vapula")
                    if self._same_api_origin(location) and self.token:
                        follow.add_unredirected_header("Authorization", f"Bearer {self.token}")
                    try:
                        return opener.open(follow, timeout=30)
                    except urllib.error.HTTPError as exc2:
                        exc2.close()
                        raise GitHubError(exc2.code, "commit archive unavailable") from None
                    except urllib.error.URLError:
                        raise GitHubError(0, "could not reach the archive service") from None
                raise GitHubError(0, "commit archive redirected to untrusted host") from None
            raise GitHubError(code, "commit archive unavailable") from None
        except urllib.error.URLError:
            raise GitHubError(0, "could not reach the archive service") from None

    # --- Identity & repository lookup ---

    def bot_login(self) -> str:
        return (self.request("/user") or {}).get("login") or ""

    def repo_info(self, repo: str) -> dict:
        return self.request(f"/repos/{repo}") or {}

    def _lookup_repo(self, repo: str):
        info, landed = self._request(f"/repos/{repo}")
        if not isinstance(info, dict):
            return {}
        full = info.get("full_name") or ""
        if full and full.casefold() != repo.casefold():
            if not landed or not self._same_api_origin(landed):
                raise GitHubError(0, f"GET /repos/{repo}: repository name did not match without a redirect")
        return info

    def can_write(self, repo: str) -> bool:
        try:
            info = self._lookup_repo(repo)
        except GiteaError as exc:
            if exc.status in (403, 404):
                return False
            raise
        perms = info.get("permissions") or {}
        return bool(perms.get("push") or perms.get("admin") or perms.get("maintain"))

    def canonical_repo(self, repo: str) -> str:
        try:
            info = self._lookup_repo(repo)
        except GiteaError as exc:
            if exc.status == 404:
                return repo
            raise
        return info.get("full_name") or repo

    def repo_exists(self, repo: str) -> bool:
        try:
            self.request(f"/repos/{repo}")
            return True
        except GiteaError as exc:
            if exc.status == 404:
                return False
            raise

    def find_writable_repos(self, name: str) -> list[str]:
        if "/" in name:
            try:
                info = self._lookup_repo(name)
            except GiteaError as exc:
                if exc.status in (403, 404):
                    return []
                raise
            perms = info.get("permissions") or {}
            if info.get("archived") or not (perms.get("push") or perms.get("admin") or perms.get("maintain")):
                return []
            return [info.get("full_name") or name]
        # List authenticated user's accessible repos and filter by exact name match.
        matches = []
        page = 1
        while page <= 5:
            rows = self.request(f"/user/repos?per_page=100&page={page}&affiliation=owner,collaborator,organization_member") or []
            for row in rows:
                if not isinstance(row, dict) or row.get("archived"):
                    continue
                if (row.get("name") or "").casefold() != name.casefold():
                    continue
                perms = row.get("permissions") or {}
                if perms.get("push") or perms.get("admin") or perms.get("maintain"):
                    full = row.get("full_name")
                    if full:
                        matches.append(full)
            if len(rows) < 100:
                break
            page += 1
        return sorted(set(matches))

    def create_org_repo(self, org: str, name: str, description: str = ""):
        payload = {
            "name": name,
            "description": description,
            "private": True,
            "auto_init": True,
            "gitignore_template": "Python",
        }
        try:
            return self.request(f"/orgs/{org}/repos", "POST", payload)
        except GiteaError as exc:
            # Fall back to authenticated user's own namespace if *org* is the user's login.
            if exc.status == 404 and org.casefold() == self.bot_login().casefold():
                return self.request("/user/repos", "POST", payload)
            raise

    def rename_repo(self, repo: str, new_name: str):
        return self.request(f"/repos/{repo}", "PATCH", {"name": new_name})

    def set_description(self, repo: str, text: str):
        self.request(f"/repos/{repo}", "PATCH", {"description": text})

    # --- Files, settings & branches ---

    def _contents(self, repo: str, path: str, ref: str):
        return self.request(f"/repos/{repo}/contents/{quote(path)}?ref={quote(ref, safe='')}")

    def fetch_file(self, repo: str, path: str, *, ref: str | None = None, strict: bool = False):
        suffix = f"?ref={quote(ref, safe='')}" if ref else ""
        try:
            found = self.request(f"/repos/{repo}/contents/{quote(path)}{suffix}")
        except GiteaError as exc:
            if exc.status == 404:
                return None
            if strict:
                raise
            return None
        if not isinstance(found, dict) or found.get("encoding") != "base64":
            if strict:
                raise ValueError("unexpected GitHub content response")
            return None
        return base64.b64decode(found["content"]).decode()

    def settings(self, repo: str, *, base: str | None = None):
        ref = f"refs/heads/{base}" if base else None
        return project.config(repo, lambda path: self.fetch_file(repo, path, ref=ref, strict=True))

    def branch_exists(self, repo: str, branch: str) -> bool:
        try:
            self.request(f"/repos/{repo}/branches/{quote(branch, safe='')}")
            return True
        except GiteaError as exc:
            if exc.status == 404:
                return False
            raise

    def branch_sha(self, repo: str, branch: str) -> str:
        remote = self.request(f"/repos/{repo}/branches/{quote(branch, safe='')}") or {}
        commit = remote.get("commit") or {}
        return (commit.get("sha") or commit.get("id") or "").strip()

    def ensure_branch(self, repo: str, branch: str) -> None:
        if self.branch_exists(repo, branch):
            return
        default = self.repo_info(repo)["default_branch"]
        ref_data = self.request(f"/repos/{repo}/git/ref/heads/{quote(default, safe='')}") or {}
        sha = ((ref_data.get("object") or {}).get("sha") or "").strip()
        if not sha:
            raise GitHubError(0, f"could not resolve default branch {default} sha for {repo}")
        self.request(f"/repos/{repo}/git/refs", "POST", {
            "ref": f"refs/heads/{branch}",
            "sha": sha,
        })

    # --- Pull requests ---

    def update_pull_body(self, repo: str, number: int, body: str):
        return self.request(f"/repos/{repo}/pulls/{number}", "PATCH", {"body": body})

    def review_pull(self, repo: str, *, head: str, title, body: str):
        default = self.repo_info(repo)["default_branch"]
        if head == default:
            return None
        comparison = self.request(f"/repos/{repo}/compare/{quote(default, safe='')}...{quote(head, safe='')}") or {}
        if not comparison.get("ahead_by"):
            return None
        title = title(default)
        owner = repo.split("/", 1)[0]
        query = urlencode({"state": "open", "head": f"{owner}:{head}", "base": default, "per_page": 50})
        for pull in self.request(f"/repos/{repo}/pulls?{query}") or []:
            if ((pull.get("head") or {}).get("ref") == head
                    and (pull.get("base") or {}).get("ref") == default):
                old = pull.get("body") or ""
                start = body.split("\n", 1)[0]
                end = body.rsplit("\n", 1)[-1]
                if start.startswith("<!-- fleet-job:") and end.startswith("<!-- fleet-job:"):
                    left = old.find(start)
                    right = old.find(end, left + len(start)) if left >= 0 else -1
                    if right >= 0:
                        updated = old[:left] + body + old[right + len(end):]
                    else:
                        updated = old.rstrip() + ("\n\n" if old.strip() else "") + body
                else:
                    kept = ""
                    if PROPOSALS_START in old and PROPOSALS_END in old:
                        kept = old[old.index(PROPOSALS_START):old.index(PROPOSALS_END) + len(PROPOSALS_END)]
                    updated = body.rstrip() + ("\n\n" + kept if kept else "")
                if updated != old:
                    self.update_pull_body(repo, pull["number"], updated)
                return {**pull, "body": updated}
        return self.request(f"/repos/{repo}/pulls", "POST", {
            "title": title, "body": body, "head": head, "base": default,
        })

    def open_review_pull(self, repo: str, head: str):
        default = self.repo_info(repo)["default_branch"]
        if not head or head == default:
            return None
        owner = repo.split("/", 1)[0]
        query = urlencode({"state": "open", "head": f"{owner}:{head}", "base": default, "per_page": 50})
        for pull in self.request(f"/repos/{repo}/pulls?{query}") or []:
            if ((pull.get("head") or {}).get("ref") == head
                    and (pull.get("base") or {}).get("ref") == default):
                return {
                    "number": pull["number"],
                    "url": pull.get("html_url") or self.pull_url(repo, pull["number"]),
                }
        return None

    def on_default(self, repo: str, sha: str) -> bool:
        if not sha:
            return False
        default = self.repo_info(repo)["default_branch"]
        comparison = self.request(f"/repos/{repo}/compare/{quote(default, safe='')}...{quote(sha, safe='')}") or {}
        return not comparison.get("ahead_by")

    def open_pull(self, repo: str, *, head: str, base: str, title: str, body: str, origin_only: bool = False):
        owner = repo.split("/", 1)[0]
        query = urlencode({"state": "open", "head": f"{owner}:{head}", "base": base, "per_page": 50})
        for pull in self.request(f"/repos/{repo}/pulls?{query}") or []:
            if ((pull.get("head") or {}).get("ref") == head
                    and (pull.get("base") or {}).get("ref") == base
                    and (not origin_only or (
                        ((pull.get("head") or {}).get("repo") or {}).get("full_name", "").casefold() == repo.casefold()
                        and ((pull.get("base") or {}).get("repo") or {}).get("full_name", "").casefold() == repo.casefold()))):
                return pull
        return self.request(f"/repos/{repo}/pulls", "POST", {
            "title": title, "body": body, "head": head, "base": base,
        })

    def pull(self, repo: str, number: int):
        return self.request(f"/repos/{repo}/pulls/{number}")

    def pull_for_branch(self, repo: str, head: str):
        owner = repo.split("/", 1)[0]
        page = 1
        while True:
            query = urlencode({"state": "all", "head": f"{owner}:{head}", "per_page": 50, "page": page})
            pulls = self.request(f"/repos/{repo}/pulls?{query}") or []
            for pull in pulls:
                if (pull.get("head") or {}).get("ref") == head:
                    return pull
            if len(pulls) < 50:
                return None
            page += 1

    def close_pull(self, repo: str, number: int, comment: str) -> None:
        self.request(f"/repos/{repo}/issues/{number}/comments", "POST", {"body": comment})
        self.request(f"/repos/{repo}/pulls/{number}", "PATCH", {"state": "closed"})

    # --- CI, statuses & merges ---

    def check_state(self, repo: str, sha: str) -> str:
        """Combine GitHub Check Runs and legacy Commit Statuses via fleet.merge.check_state."""
        combined = []
        try:
            runs_resp = self.request(f"/repos/{repo}/commits/{quote(sha, safe='')}/check-runs?per_page=100") or {}
            combined.extend(_normalize_check_runs(runs_resp.get("check_runs") or []))
        except GiteaError as exc:
            # Fine-grained tokens without checks:read may get 403; fall back to commit statuses.
            if exc.status != 403:
                raise
        status_resp = self.request(f"/repos/{repo}/commits/{quote(sha, safe='')}/status") or {}
        combined.extend(_normalize_commit_statuses(status_resp.get("statuses") or []))
        return merge.check_state(combined)

    def has_workflows(self, repo: str, ref: str, *, assume_on_limit: bool = True):
        unknown = False
        for top in GITHUB_WORKFLOW_DIRS:
            try:
                found = self._contents(repo, top, ref)
            except GiteaError as exc:
                if exc.status == 404:
                    continue
                raise
            if not isinstance(found, list):
                continue
            pending, listed = [found], 1
            top_unknown = False
            while pending:
                for entry in pending.pop():
                    if not isinstance(entry, dict):
                        continue
                    name, path = str(entry.get("name") or ""), str(entry.get("path") or "")
                    if entry.get("type") == "file" and name.endswith((".yml", ".yaml")):
                        return True
                    if entry.get("type") == "dir" and path:
                        listed += 1
                        if listed > WORKFLOW_LISTINGS:
                            if assume_on_limit:
                                return True
                            unknown = top_unknown = True
                            break
                        listing = self._contents(repo, path, ref)
                        pending.append(listing if isinstance(listing, list) else [])
                if top_unknown:
                    break
        return None if unknown else False

    def ci_workflow_problem(self, repo: str, ref: str):
        info = self.repo_info(repo)
        if not self.branch_exists(repo, ref):
            ref = info.get("default_branch") or ref

        def list_dir(path):
            if not path:
                return self.request(f"/repos/{repo}/contents?ref={quote(ref, safe='')}")
            return self._contents(repo, path, ref)

        def read_file(path):
            return self.fetch_file(repo, path, ref=ref, strict=True)

        def actions_enabled():
            try:
                perms = self.request(f"/repos/{repo}/actions/permissions") or {}
                return perms.get("enabled")
            except GiteaError as exc:
                if exc.status in (403, 404):
                    return None
                raise

        return scanner_ci.workflow_files_problem(
            repo, ref, list_dir, read_file, actions_enabled=actions_enabled)

    def create_status(self, repo: str, sha: str, state: str, context: str, description: str) -> None:
        self.request(f"/repos/{repo}/statuses/{quote(sha, safe='')}", "POST", {
            "state": state,
            "context": context,
            "description": description[:STATUS_DESCRIPTION_LIMIT],
        })

    def require_merge_authority(self, repo: str, *, base: str | None = None) -> None:
        if base:
            merge.require_authority(lambda path: self.fetch_file(repo, path, ref=f"refs/heads/{base}"), base=base)
        else:
            merge.require_authority(lambda path: self.fetch_file(repo, path))

    def merge(self, repo: str, number: int, head: str | None = None, *, base: str | None = None) -> None:
        """Merge a pull request; with *head*, GitHub refuses (409) unless that is still its head SHA."""
        self.require_merge_authority(repo, base=base)
        payload = {"merge_method": "merge", **({"sha": head} if head else {})}
        self.request(f"/repos/{repo}/pulls/{number}/merge", "PUT", payload)

    # --- Labels & worker evidence ---

    def _ensure_label(self, repo: str, name: str, *, color: str, description: str) -> None:
        try:
            self.request(f"/repos/{repo}/labels/{quote(name, safe='')}")
            return
        except GiteaError as exc:
            if exc.status != 404:
                raise
        try:
            self.request(f"/repos/{repo}/labels", "POST", {
                "name": name, "color": color.lstrip("#"), "description": description,
            })
        except GiteaError as exc:
            if exc.status != 422:  # already created concurrently
                raise

    def add_label(self, repo: str, number: int, name: str, *,
                  color: str = "fbca04", description: str = "Requires owner check") -> None:
        self._ensure_label(repo, name, color=color, description=description)
        self.request(f"/repos/{repo}/issues/{number}/labels", "POST", {"labels": [name]})

    def set_risk_label(self, repo: str, number: int, risk: str) -> None:
        if risk not in RISK_LABEL_COLORS:
            raise ValueError(f"unknown risk level: {risk}")
        target = f"risk:{risk}"
        self._ensure_label(repo, target, color=RISK_LABEL_COLORS[risk],
                           description=f"Automated {risk}-risk change")
        current = self.request(f"/repos/{repo}/issues/{number}/labels") or []
        names = {str(lbl.get("name") or "") for lbl in current if isinstance(lbl, dict)}
        for other in names:
            if other.startswith("risk:") and other != target:
                try:
                    self.request(f"/repos/{repo}/issues/{number}/labels/{quote(other, safe='')}", "DELETE")
                except GiteaError as exc:
                    if exc.status != 404:
                        raise
        if target not in names:
            self.request(f"/repos/{repo}/issues/{number}/labels", "POST", {"labels": [target]})

    def attach_worker_evidence(self, repo: str, number: int, archive) -> None:
        """Record a bounded text summary of worker evidence in the PR body.

        GitHub's REST API does not expose issue attachment uploads, so we inline the
        bounded summary block without asset links.
        """
        summary = evidence.format_pr_block(archive, []) if hasattr(evidence, "format_pr_block") else ""
        block = f"{WORKER_EVIDENCE_START}\n{summary.strip() or 'Worker evidence captured locally.'}\n{WORKER_EVIDENCE_END}"
        pull = self.pull(repo, number) or {}
        body = pull.get("body") or ""
        if WORKER_EVIDENCE_START in body and WORKER_EVIDENCE_END in body:
            left = body.index(WORKER_EVIDENCE_START)
            right = body.index(WORKER_EVIDENCE_END, left) + len(WORKER_EVIDENCE_END)
            updated = body[:left] + block + body[right:]
        elif WORKER_EVIDENCE_PENDING in body:
            updated = body.replace(WORKER_EVIDENCE_PENDING, block, 1)
        else:
            updated = body.rstrip() + ("\n\n" if body.strip() else "") + block
        if updated != body:
            self.update_pull_body(repo, number, updated)
