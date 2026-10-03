"""The messenger's Gitea client. The token is sent only as a header and is
scrubbed from every error message."""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request

from fleet import merge, project


class GiteaError(RuntimeError):
    def __init__(self, status, detail):
        super().__init__(f"Gitea {status}: {detail}")
        self.status = status


class Client:
    def __init__(self, base, token):
        self.base = base.rstrip("/")
        self.token = token

    def request(self, path, method="GET", payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(f"{self.base}/api/v1{path}", data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"token {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read().decode()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")
            if self.token:
                detail = detail.replace(self.token, "[redacted]")  # before truncation can split it
            detail = detail[:300]
            raise GiteaError(exc.code, f"{method} {path}: {detail}") from None
        except urllib.error.URLError as exc:
            raise GiteaError(0, f"{method} {path}: {exc.reason}") from None

    def bot_login(self):
        return self.request("/user")["login"]

    def can_write(self, repo):
        try:
            found = self.request(f"/repos/{repo}") or {}
        except GiteaError:
            return False
        return bool((found.get("permissions") or {}).get("push"))

    def repo_exists(self, repo):
        """False only when Gitea answers 404 for the repository itself."""
        try:
            self.request(f"/repos/{repo}")
        except GiteaError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def fetch_file(self, repo, path):
        try:
            found = self.request(f"/repos/{repo}/contents/{path}")
        except GiteaError as exc:
            if exc.status == 404:
                return None
            raise
        if not found or found.get("encoding") != "base64":
            return None
        return base64.b64decode(found["content"]).decode()

    def settings(self, repo):
        return project.config(repo, lambda path: self.fetch_file(repo, path))

    def ensure_branch(self, repo, branch):
        try:
            self.request(f"/repos/{repo}/branches/{branch}")
            return
        except GiteaError as exc:
            if exc.status != 404:
                raise
        default = self.request(f"/repos/{repo}")["default_branch"]
        self.request(f"/repos/{repo}/branches", "POST",
                     {"new_branch_name": branch, "old_branch_name": default})

    def open_pull(self, repo, *, head, base, title, body):
        for pull in self.request(f"/repos/{repo}/pulls?state=open&limit=50") or []:
            if ((pull.get("head") or {}).get("ref") == head
                    and (pull.get("base") or {}).get("ref") == base):
                return pull
        return self.request(f"/repos/{repo}/pulls", "POST",
                            {"title": title, "body": body, "head": head, "base": base})

    def pull(self, repo, number):
        return self.request(f"/repos/{repo}/pulls/{number}")

    def check_state(self, repo, sha):
        status = self.request(f"/repos/{repo}/commits/{sha}/status") or {}
        return merge.check_state(status.get("statuses") or [])

    def merge(self, repo, number):
        self.request(f"/repos/{repo}/pulls/{number}/merge", "POST", {"Do": "merge"})

    def close_pull(self, repo, number, comment):
        self.request(f"/repos/{repo}/issues/{number}/comments", "POST", {"body": comment})
        self.request(f"/repos/{repo}/pulls/{number}", "PATCH", {"state": "closed"})

    def clone_url(self, repo):
        return f"https://{self.base.split('//', 1)[1]}/{repo}.git"

    def create_org_repo(self, org, name, description=""):
        # The Python .gitignore keeps __pycache__ and *.pyc out of the candidate:
        # publication rejects generated artifacts, so without it a new repo's
        # first test run would make every attempt unpublishable.
        return self.request(f"/orgs/{org}/repos", "POST", {
            "name": name, "description": description, "private": True,
            "auto_init": True, "default_branch": "main", "gitignores": "Python"})

    def rename_repo(self, repo, new_name):
        return self.request(f"/repos/{repo}", "PATCH", {"name": new_name})

    def set_description(self, repo, text):
        self.request(f"/repos/{repo}", "PATCH", {"description": text})
