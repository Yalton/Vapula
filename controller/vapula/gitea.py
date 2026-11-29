"""Vapula's Gitea client. The token is sent only as a header and is
scrubbed from every error message."""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from fleet import evidence, merge, project, scanner_ci

# Where Gitea Actions looks for workflow files: its own directory and GitHub's.
WORKFLOW_DIRS = (".gitea/workflows", ".github/workflows")
STATUS_DESCRIPTION_LIMIT = 140
# The scanner's memory-proposal block in a review pull request body (fleet/bead_work.py).
PROPOSALS_START, PROPOSALS_END = "<!-- fleet-memory-proposals:start -->", "<!-- fleet-memory-proposals:end -->"
WORKFLOW_LISTINGS = 20  # directory listings has_workflows makes before it assumes CI
WORKER_EVIDENCE_START = "<!-- fleet-worker-evidence:start -->"
WORKER_EVIDENCE_END = "<!-- fleet-worker-evidence:end -->"
WORKER_EVIDENCE_PENDING = "<!-- fleet-worker-evidence:pending -->"
RISK_LABEL_COLORS = {"low": "2da44e", "medium": "d29922", "high": "d73a49"}
RISK_PENDING = "<!-- fleet-risk:pending -->"


class GiteaError(RuntimeError):
    def __init__(self, status, detail, *, forge="Gitea"):
        super().__init__(f"{forge} {status}: {detail}")
        self.status = status


class _NoArchiveRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # The caller authorized this repository name. A moved repository may be out of scope.
        return None


class Client:
    kind = "gitea"

    def __init__(self, base, token):
        self.base = base.rstrip("/")
        self.token = token

    def repo_url(self, repo):
        return f"{self.base}/{repo}"

    def pull_url(self, repo, number):
        return f"{self.base}/{repo}/pulls/{number}"

    def repo_info(self, repo):
        return self.request(f"/repos/{repo}") or {}

    def branch_sha(self, repo, branch):
        remote = self.request(f"/repos/{repo}/branches/{quote(branch, safe='')}") or {}
        return ((remote.get("commit") or {}).get("id") or "").strip()

    def update_pull_body(self, repo, number, body):
        return self.request(f"/repos/{repo}/pulls/{number}", "PATCH", {"body": body})

    def request(self, path, method="GET", payload=None):
        return self._request(path, method, payload)[0]

    def open_commit_archive(self, repo, commit):
        """Open the gzip archive of an already authorized repository and validated commit ID."""
        owner, name = (quote(part, safe="") for part in repo.split("/"))
        url = f"{self.base}/api/v1/repos/{owner}/{name}/archive/{quote(commit, safe='')}.tar.gz"
        req = urllib.request.Request(url)
        req.add_unredirected_header("Authorization", f"token {self.token}")
        try:
            return urllib.request.build_opener(_NoArchiveRedirect()).open(req, timeout=30)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise GiteaError(exc.code, "commit archive unavailable") from None
        except urllib.error.URLError:
            raise GiteaError(0, "could not reach the archive service") from None

    def _request(self, path, method="GET", payload=None):
        """(decoded body, the URL that answered): after a redirect, the URL it landed on."""
        return self._send(f"{self.base}/api/v1{path}", path, method, payload, hops=1)

    def _same_origin(self, url):
        """True when *url* is on this client's Gitea: same scheme, host and port."""
        def origin(value):
            parts = urlsplit(value)
            port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
            return parts.scheme, (parts.hostname or "").casefold(), port
        return origin(url) == origin(self.base)

    def _send(self, url, path, method, payload, hops):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        # Never copied onto a redirect, so the token cannot follow one to another host. A
        # redirect within this Gitea (a transferred repository's old name) is repeated
        # below with the token, at the address it pointed to.
        req.add_unredirected_header("Authorization", f"token {self.token}")

        def redirected(landed):
            if not landed or not landed.startswith(("http://", "https://")) or landed == url:
                return None
            if not self._same_origin(landed):
                raise GiteaError(0, f"{method} {path}: redirected to another host; not followed")
            if hops <= 0:
                raise GiteaError(0, f"{method} {path}: redirected more than once; not followed")
            return self._send(landed, path, method, payload, hops - 1)

        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read().decode()
                landed = resp.geturl() if hasattr(resp, "geturl") else None  # unknown: no redirect trusted
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode(errors="replace")
            finally:
                exc.close()
            again = redirected(exc.geturl() if hasattr(exc, "geturl") else None)
            if again is not None:
                return again
            if self.token:
                detail = detail.replace(self.token, "[redacted]")  # before truncation can split it
            detail = detail[:300]
            raise GiteaError(exc.code, f"{method} {path}: {detail}") from None
        except urllib.error.URLError as exc:
            raise GiteaError(0, f"{method} {path}: {exc.reason}") from None
        again = redirected(landed)
        if again is not None:
            return again  # answered without the token; asked again with it
        return (json.loads(body) if body else None), landed

    def upload_issue_attachment(self, repo, number, name, data):
        """Upload one bounded controller-copy as a PR issue attachment."""
        if len(data) > evidence.MAX_FILE_BYTES or not evidence._NAME.fullmatch(name):
            raise ValueError("worker attachment is too large or has an unsafe name")
        boundary = uuid.uuid4().hex
        path = f"/repos/{repo}/issues/{int(number)}/assets?{urlencode({'name': name})}"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"attachment\"; "
                f"filename=\"{name}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode()
                + data + f"\r\n--{boundary}--\r\n".encode())
        req = urllib.request.Request(f"{self.base}/api/v1{path}", data=body, method="POST")
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        req.add_header("Authorization", f"token {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode(errors="replace")
            finally:
                exc.close()
            detail = detail.replace(self.token, "[redacted]") if self.token else detail
            raise GiteaError(exc.code, f"POST {path}: {detail[:300]}") from None
        except urllib.error.URLError as exc:
            raise GiteaError(0, f"POST {path}: {exc.reason}") from None

    def attach_worker_evidence(self, repo, number, archive):
        """Idempotently link worker proof on a PR without putting it in Git."""
        archives = [Path(archive)] if isinstance(archive, (str, Path)) else [Path(item) for item in archive]
        if not any(evidence.render_worker(item) for item in archives):
            return
        existing = self.request(f"/repos/{repo}/issues/{int(number)}/assets") or []
        by_name = {item.get("name"): item for item in existing if isinstance(item, dict)}
        sections = []
        for archive in archives:
            links = {}
            for item in evidence.worker_files(archive):
                path = item["path"]
                prefix = f"fleet-{hashlib.sha256(item['bytes']).hexdigest()[:12]}-"
                basename = Path(path).name
                suffix = Path(basename).suffix
                limit = 100 - len(prefix)
                if len(basename) > limit:
                    basename = basename[:limit - len(suffix)] + suffix
                name = prefix + basename
                asset = by_name.get(name) or self.upload_issue_attachment(repo, number, name, item["bytes"])
                url = asset.get("browser_download_url") if isinstance(asset, dict) else None
                if not isinstance(url, str) or not url.startswith(self.base + "/"):
                    raise GiteaError(0, "attachment returned an unsafe download URL")
                links[path] = url
                by_name[name] = asset
            section = evidence.render_worker(archive, links)
            if section:
                sections.append(section)
        section = "\n\n".join(sections)[:evidence.MAX_RENDER_CHARS]
        pull = self.pull(repo, number)
        body = pull.get("body") or ""
        if WORKER_EVIDENCE_START in body and WORKER_EVIDENCE_END in body:
            left = body.index(WORKER_EVIDENCE_START)
            right = body.index(WORKER_EVIDENCE_END, left) + len(WORKER_EVIDENCE_END)
            updated = body[:left] + WORKER_EVIDENCE_START + "\n" + section + "\n" + WORKER_EVIDENCE_END + body[right:]
        else:
            updated = body.rstrip() + "\n\n" + WORKER_EVIDENCE_START + "\n" + section + "\n" + WORKER_EVIDENCE_END
        if updated != body:
            updated = updated.replace(WORKER_EVIDENCE_PENDING, "")
            self.request(f"/repos/{repo}/pulls/{int(number)}", "PATCH", {"body": updated})
        elif WORKER_EVIDENCE_PENDING in body:
            self.request(f"/repos/{repo}/pulls/{int(number)}", "PATCH",
                         {"body": body.replace(WORKER_EVIDENCE_PENDING, "")})

    def bot_login(self):
        return self.request("/user")["login"]

    def set_risk_label(self, repo, number, risk):
        """Keep exactly one fleet risk label on a PR, preserving unrelated labels."""
        if not isinstance(risk, str) or risk not in RISK_LABEL_COLORS:
            raise ValueError("invalid review risk")
        wanted = f"risk:{risk}"
        def repository_labels():
            found = []
            for page in range(1, 11):
                batch = self.request(f"/repos/{repo}/labels?limit=100&page={page}") or []
                found.extend(batch)
                if len(batch) < 100:
                    return found
            raise GiteaError(0, "too many repository labels to find the risk label")

        labels = repository_labels()
        if not any(item.get("name") == wanted for item in labels):
            try:
                self.request(f"/repos/{repo}/labels", "POST",
                             {"name": wanted, "color": RISK_LABEL_COLORS[risk],
                              "description": "Fleet review risk"})
            except GiteaError as exc:
                if exc.status not in {409, 422} or not any(
                        item.get("name") == wanted for item in repository_labels()):
                    raise
        path = f"/repos/{repo}/issues/{int(number)}/labels"
        current = self.request(path) or []
        for item in current:
            if item.get("name") in {f"risk:{name}" for name in RISK_LABEL_COLORS if name != risk}:
                self.request(f"{path}/{int(item['id'])}", "DELETE")
        if not any(item.get("name") == wanted for item in current):
            self.request(path, "POST", {"labels": [wanted]})
        pull = self.pull(repo, number)
        body = pull.get("body") or ""
        if RISK_PENDING in body:
            self.request(f"/repos/{repo}/pulls/{int(number)}", "PATCH",
                         {"body": body.replace(RISK_PENDING, "")})

    def add_label(self, repo, number, name, *, color="fbca04", description="Requires owner check"):
        """Ensure *name* exists on *repo* and is attached to issue/PR *number*, preserving other labels."""
        def repository_labels():
            found = []
            for page in range(1, 11):
                batch = self.request(f"/repos/{repo}/labels?limit=100&page={page}") or []
                found.extend(batch)
                if len(batch) < 100:
                    return found
            raise GiteaError(0, f"too many repository labels to find {name}")

        labels = repository_labels()
        if not any(item.get("name") == name for item in labels):
            try:
                self.request(f"/repos/{repo}/labels", "POST",
                             {"name": name, "color": color, "description": description})
            except GiteaError as exc:
                if exc.status not in {409, 422} or not any(
                        item.get("name") == name for item in repository_labels()):
                    raise
        path = f"/repos/{repo}/issues/{int(number)}/labels"
        current = self.request(path) or []
        if not any(item.get("name") == name for item in current):
            self.request(path, "POST", {"labels": [name]})

    def can_write(self, repo):
        try:
            found = self.request(f"/repos/{repo}") or {}
        except GiteaError:
            return False
        return bool((found.get("permissions") or {}).get("push"))

    def _lookup_repo(self, repo):
        """The repository record for owner/name *repo*, and its full name when Gitea's answer is
        that repository: the name asked for, or, after a transfer or rename, the name Gitea
        redirected to (the old name's API path redirects to the new one). A record naming some
        other repository without that redirect is not trusted: full name None."""
        owner, name = repo.split("/", 1)
        found, landed = self._request(f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}")
        full_name = found.get("full_name") if isinstance(found, dict) else None
        if not isinstance(full_name, str) or "/" not in full_name:
            return found, None
        if full_name.casefold() == repo.casefold():
            return found, full_name
        new_owner, new_name = full_name.split("/", 1)
        moved = f"{self.base}/api/v1/repos/{quote(new_owner, safe='')}/{quote(new_name, safe='')}"
        return found, (full_name if (landed or "").split("?", 1)[0].casefold() == moved.casefold() else None)

    def canonical_repo(self, repo):
        """Resolve an owner/name against Gitea; never use a caller-supplied path as identity.
        A moved repository resolves to its new name (vap-bhwi)."""
        _, full_name = self._lookup_repo(repo)
        if full_name is None:
            raise GiteaError(0, "repository lookup returned an unexpected identity")
        return full_name

    def repo_exists(self, repo):
        """False only when Gitea answers 404 for the repository itself."""
        try:
            self.request(f"/repos/{repo}")
        except GiteaError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def find_writable_repos(self, name):
        """Exact writable matches among repositories visible to this token."""
        wanted = name.casefold()
        if "/" in name:
            try:
                found, full_name = self._lookup_repo(name)  # a moved repository answers with its new name
            except GiteaError as exc:
                if exc.status == 404:
                    return []
                raise
            return [full_name] if (full_name and (found.get("permissions") or {}).get("push")
                                   and not found.get("archived")) else []
        matches = set()
        page_size = 50
        for page in range(1, 11):
            path = "/repos/search?" + urlencode({"q": name, "limit": page_size, "page": page,
                                                   "private": "true", "includeDesc": "false"})
            result = self.request(path)
            if not isinstance(result, dict) or result.get("ok") is not True or not isinstance(result.get("data"), list):
                raise GiteaError(0, "repository search returned an invalid response")
            for found in result["data"]:
                if (isinstance(found, dict) and found.get("name", "").casefold() == wanted
                        and (found.get("permissions") or {}).get("push") and not found.get("archived")):
                    full_name = found.get("full_name")
                    if isinstance(full_name, str):
                        matches.add(full_name)
            if len(result["data"]) < page_size:
                return sorted(matches, key=str.casefold)
        raise GiteaError(0, "repository search has too many results; enter owner/name")

    def fetch_file(self, repo, path, *, ref=None, strict=False):
        """Read from an explicit ref, or the default branch. Strict reads reject invalid responses."""
        try:
            found = (self._contents(repo, path, ref) if ref is not None
                     else self.request(f"/repos/{repo}/contents/{path}"))
        except GiteaError as exc:
            if exc.status == 404:
                return None
            raise
        if not found or found.get("encoding") != "base64":
            if strict:
                raise ValueError("unexpected Gitea content response")
            return None
        return base64.b64decode(found["content"]).decode()

    def settings(self, repo, *, base=None):
        def read(path):
            if base:
                raw = self.fetch_file(repo, path, ref=f"refs/heads/{base}", strict=True)
                if raw is not None:
                    return raw
            return self.fetch_file(repo, path)

        return project.config(repo, read)

    def branch_exists(self, repo, branch):
        try:
            self.request(f"/repos/{repo}/branches/{quote(branch, safe='')}")
        except GiteaError as exc:
            if exc.status == 404:
                return False
            raise
        return True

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

    def review_pull(self, repo, *, head, title, body):
        """Open, or reuse and update, the *head* -> default-branch pull request a person reviews.

        *title* is called with the default branch's name.

        None when *head* is the default branch or has no commits ahead of it. An open pull request
        with the same head and base is reused whoever opened it (agent-fleet-scan.py's
        open_review_pull opens the same one), its body replaced but its memory proposals kept.
        Never merged here.
        """
        default = self.request(f"/repos/{repo}")["default_branch"]
        if head == default:
            return None
        comparison = self.request(f"/repos/{repo}/compare/{default}...{head}") or {}
        if not comparison.get("total_commits"):
            return None
        title = title(default)  # the caller names the default branch only Gitea knows
        for pull in self.request(f"/repos/{repo}/pulls?state=open&limit=50") or []:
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
                    # Other callers still replace their own body, retaining scanner proposals.
                    kept = ""
                    if PROPOSALS_START in old and PROPOSALS_END in old:
                        kept = old[old.index(PROPOSALS_START):old.index(PROPOSALS_END) + len(PROPOSALS_END)]
                    updated = body.rstrip() + ("\n\n" + kept if kept else "")
                if updated != old:
                    self.request(f"/repos/{repo}/pulls/{pull['number']}", "PATCH", {"body": updated})
                return {**pull, "body": updated}
        return self.request(f"/repos/{repo}/pulls", "POST",
                            {"title": title, "body": body, "head": head, "base": default})

    def open_review_pull(self, repo, head):
        """The open *head* -> default-branch pull request, as {number, url}, or None. Read only:
        the Projects page links it (vap-iriw); review_pull opens it."""
        default = self.request(f"/repos/{repo}")["default_branch"]
        if not head or head == default:
            return None
        for pull in self.request(f"/repos/{repo}/pulls?state=open&limit=50") or []:
            if ((pull.get("head") or {}).get("ref") == head
                    and (pull.get("base") or {}).get("ref") == default):
                return {"number": pull["number"],
                        "url": pull.get("html_url") or f"{self.base}/{repo}/pulls/{pull['number']}"}
        return None

    def on_default(self, repo, sha):
        """True when *sha* is the default branch's head or one of its ancestors.

        Gitea's three-dot compare lists the commits of *sha* that the default branch lacks; none
        means the default branch already holds it. An empty *sha* is never on it.
        """
        if not sha:
            return False
        default = self.request(f"/repos/{repo}")["default_branch"]
        comparison = self.request(f"/repos/{repo}/compare/{default}...{sha}") or {}
        return not comparison.get("total_commits")

    def open_pull(self, repo, *, head, base, title, body, origin_only=False):
        for pull in self.request(f"/repos/{repo}/pulls?state=open&limit=50") or []:
            if ((pull.get("head") or {}).get("ref") == head
                    and (pull.get("base") or {}).get("ref") == base
                    and (not origin_only or (
                        ((pull.get("head") or {}).get("repo") or {}).get("full_name", "").casefold() == repo.casefold()
                        and ((pull.get("base") or {}).get("repo") or {}).get("full_name", "").casefold() == repo.casefold()))):
                return pull
        return self.request(f"/repos/{repo}/pulls", "POST",
                            {"title": title, "body": body, "head": head, "base": base})

    def pull(self, repo, number):
        return self.request(f"/repos/{repo}/pulls/{number}")

    def pull_for_branch(self, repo, head):
        """Find a piece PR even when creation succeeded remotely but its reply was lost."""
        page = 1
        while True:
            pulls = self.request(f"/repos/{repo}/pulls?state=all&limit=50&page={page}") or []
            for pull in pulls:
                if (pull.get("head") or {}).get("ref") == head:
                    return pull
            if len(pulls) < 50:
                return None
            page += 1

    def check_state(self, repo, sha):
        status = self.request(f"/repos/{repo}/commits/{sha}/status") or {}
        return merge.check_state(status.get("statuses") or [])

    def has_workflows(self, repo, ref, *, assume_on_limit=True):
        """True when *ref* holds a workflow file, by Gitea 1.27's own rule.

        modules/actions/workflows.go ListWorkflows takes the first directory of WORKFLOW_DIRS
        (default .gitea/workflows, then .github/workflows) that exists in the commit and lists it
        recursively (ListEntriesRecursiveFast), keeping entries whose name ends in .yml or .yaml.
        So Gitea reads .github/workflows only when .gitea/workflows is absent, and a file in a
        subdirectory counts. This check is more conservative than that: a workflow in either
        directory counts, so a .gitea/workflows that holds no workflow beside a
        .github/workflows/ci.yml still reads as CI. The fleet must never post fleet/verify beside
        what may be real CI (another WORKFLOW_DIRS setting, a Gitea version that reads both).
        Enrollment sets assume_on_limit=False so an incomplete listing returns None.
        """
        unknown = False
        for top in WORKFLOW_DIRS:
            try:
                found = self._contents(repo, top, ref)
            except GiteaError as exc:
                if exc.status == 404:
                    continue
                raise
            if not isinstance(found, list):
                continue  # a file, not a directory: Gitea's SubTree fails on it and tries the next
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
                                return True  # the fleet must not post beside possible CI
                            unknown = top_unknown = True
                            break
                        listing = self._contents(repo, path, ref)
                        pending.append(listing if isinstance(listing, list) else [])
                if top_unknown:
                    break
        return None if unknown else False

    def ci_workflow_problem(self, repo, ref):
        """Why no pull from *ref* can ever report checks, or None: the scanner's pre-launch
        check (fleet.scanner_ci.workflow_files_problem), for the handoff plan (vap-rvoz).

        A branch that does not exist yet is created from the default branch when work
        starts, so the default branch is checked in its place.
        """
        info = self.request(f"/repos/{repo}")
        try:
            self.request(f"/repos/{repo}/branches/{quote(ref, safe='')}")
        except GiteaError as exc:
            if exc.status != 404:
                raise
            ref = info.get("default_branch") or ref

        def list_dir(path):
            if not path:
                return self.request(f"/repos/{repo}/contents?ref={quote(ref, safe='')}")
            return self._contents(repo, path, ref)

        def read_file(path):
            try:
                found = self._contents(repo, path, ref)
            except GiteaError as exc:
                if exc.status == 404:
                    return None
                raise
            if not isinstance(found, dict) or found.get("encoding") != "base64":
                raise ValueError("unexpected Gitea content response")
            return base64.b64decode(found["content"]).decode()

        return scanner_ci.workflow_files_problem(
            repo, ref, list_dir, read_file, actions_enabled=lambda: info.get("has_actions"))

    def _contents(self, repo, path, ref):
        return self.request(f"/repos/{repo}/contents/{quote(path)}?ref={quote(ref, safe='')}")

    def create_status(self, repo, sha, state, context, description):
        """Post a commit status on *sha*. Gitea requires write access to the repository's code."""
        self.request(f"/repos/{repo}/statuses/{sha}", "POST", {
            "state": state, "context": context, "description": description[:STATUS_DESCRIPTION_LIMIT]})

    def merge(self, repo, number, head=None, *, base=None):
        """Merge a pull request; with *head*, Gitea refuses (409) unless that is still its head commit."""
        self.require_merge_authority(repo, base=base)
        self.request(f"/repos/{repo}/pulls/{number}/merge", "POST",
                     {"Do": "merge", **({"head_commit_id": head} if head else {})})

    def require_merge_authority(self, repo, *, base=None):
        if base:
            merge.require_authority(lambda path: self.fetch_file(repo, path, ref=f"refs/heads/{base}"), base=base)
        else:
            merge.require_authority(lambda path: self.fetch_file(repo, path))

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
