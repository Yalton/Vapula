"""Forge client factory: selects GitHub (token) or Gitea from configuration (vap-vbnc)."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

from vapula import gitea
from vapula.github import GITHUB_WEB_BASE, GitHubClient

_GITHUB_HOSTS = {"github.com", "www.github.com", "api.github.com"}


def is_github_url(url: str) -> bool:
    if not url:
        return False
    host = (urlsplit(url).hostname or "").casefold()
    return host in _GITHUB_HOSTS


def detect_forge(env=None) -> str:
    """Return 'github' or 'gitea' based on environment variables."""
    e = os.environ if env is None else env
    explicit = (e.get("VAPULA_FORGE") or "").strip().lower()
    if explicit in ("github", "gitea"):
        return explicit
    gitea_url = (e.get("GITEA_URL") or "").strip()
    if is_github_url(gitea_url):
        return "github"
    if not gitea_url and (e.get("GITHUB_TOKEN") or e.get("VAPULA_GITHUB_TOKEN_FILE") or e.get("GITHUB_URL")):
        return "github"
    return "gitea"


def make_client(url: str, token: str, *, forge: str | None = None, api_base: str | None = None):
    """Instantiate GitHubClient or gitea.Client."""
    kind = (forge or "").strip().lower()
    if not kind:
        kind = "github" if is_github_url(url) else "gitea"
    if kind == "github":
        return GitHubClient(token, base=url or GITHUB_WEB_BASE, api_base=api_base)
    return gitea.Client(url, token)


def from_env(env=None):
    """Build (client, forge_url, token) from environment variables and token files.

    Preserves existing Gitea behavior when GITEA_URL is set to a Gitea host, and
    supports GitHub via GITHUB_TOKEN / VAPULA_GITHUB_TOKEN_FILE / VAPULA_FORGE=github.
    """
    e = os.environ if env is None else env
    kind = detect_forge(e)
    home = Path(e.get("HOME") or str(Path.home()))
    if kind == "github":
        url = (e.get("GITHUB_URL") or e.get("GITEA_URL") or GITHUB_WEB_BASE).strip()
        api_base = (e.get("GITHUB_API_URL") or "").strip() or None
        token = (e.get("GITHUB_TOKEN") or "").strip()
        if not token:
            token_path = Path(
                e.get("VAPULA_GITHUB_TOKEN_FILE")
                or e.get("FLEET_GITEA_TOKEN_FILE")
                or home / ".config/vapula/github-token"
            )
            if token_path.exists():
                token = token_path.read_text().strip()
        client = GitHubClient(token, base=url, api_base=api_base)
        return client, client.base, token

    token_file = Path(e.get("FLEET_GITEA_TOKEN_FILE") or home / ".config/agent-fleet/gitea-token")
    token = token_file.read_text().strip()
    gitea_url = (e.get("GITEA_URL") or "").strip()
    if not gitea_url:
        raise SystemExit(
            "GITEA_URL is not set (set GITEA_URL for Gitea, or GITHUB_TOKEN / VAPULA_FORGE=github for GitHub)"
        )
    client = gitea.Client(gitea_url, token)
    return client, gitea_url, token
