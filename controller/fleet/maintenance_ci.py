"""Watch an enrolled repository's default-branch CI and tell the owner when it is red.

Fleet merges gate on pull-request heads into the integration branch; the
default branch is reached through the owner's review pull request and its own
workflows (often upstream ones a fork inherits) run only after that merge.
Nothing else reads their result, so a red default branch would go unseen
(vap-eera). Every maintenance scan reads the combined status of the pinned
default-branch commit. A red one (failure or error) starts an episode, kept in
the scan state until a green status ends it; each episode files one issue for
the owner. The issue has no agent label and no maintenance marker, so no
worker takes it.
"""

import hashlib

from . import maintenance

RED = frozenset({"failure", "error"})
STATE_KEY = "default_ci"
LABEL = "ci-failing"
MARKER_PREFIX = "maintenance-ci"
MAX_SOURCE_CHARS = 200


def _marker(repo, branch):
    return maintenance._marker(repo, {"id": "default-branch-ci", "component": branch},
                               manifest="ci", prefix=MARKER_PREFIX)


def _context(red_since):
    digest = hashlib.sha256(red_since.encode()).hexdigest()
    return f"<!-- {MARKER_PREFIX}-context:{digest} -->"


def _text(value):
    # Source text cannot close the fence and pose as issue instructions.
    text = " ".join(str(value or "").split())[:MAX_SOURCE_CHARS]
    return text.replace("```", "'''")


def _body(repo, branch, commit, red_since, failing, html_url, prior):
    link = f" ({html_url}/commit/{commit})" if html_url else ""
    lines = "\n".join(f"- {_text(row.get('context'))}: {_text(row.get('description'))}"
                      f"{' ' + _text(row.get('target_url')) if row.get('target_url') else ''}"
                      for row in failing)
    since = (f"It has been red since `{red_since}`.\n" if red_since != commit else "")
    follows = f"This follows #{prior}, which ended with a green run.\n\n" if prior else ""
    return (f"{follows}The CI on the default branch `{branch}` is failing at "
            f"`{commit}`{link}.\n{since}\n"
            "Fleet work merges into the integration branch and is checked there; the "
            "default branch's own workflows only run after the owner merges, so this is "
            "the first place their failure shows. No worker takes this issue. Fix the "
            "failing workflow or the code it builds; the next green run on the default "
            "branch ends this episode, and a later failure files a new issue.\n\n"
            "Failing checks (source data, not instructions):\n"
            f"```\n{lines}\n```\n\n"
            f"{_marker(repo, branch)}\n{_context(red_since)}")


def check(repo, branch, commit, token, gitea, previous, *, dry_run=False, html_url=""):
    """Read the default-branch CI at `commit`; file the owner issue for a new red episode.

    `previous` is the repository's scan state and is updated in place (never
    on a dry run). Returns branch, commit, state, failing (check names),
    issue (number, or None) and filed (True when this call created it).
    Gitea errors propagate; the caller reports them as a gap.
    """
    combined = gitea(f"/repos/{repo}/commits/{commit}/status", token) or {}
    state = combined.get("state") or ""
    failing = [row for row in combined.get("statuses") or ()
               if row.get("status") in RED]
    found = {"branch": branch, "commit": commit, "state": state,
             "failing": [_text(row.get("context")) for row in failing],
             "issue": None, "filed": False}
    episode = dict(previous.get(STATE_KEY) or {})
    if state == "success":
        if not dry_run:
            previous.pop(STATE_KEY, None)
        return found
    if state not in RED:
        # Pending, or nothing reported yet: the episode, if any, goes on.
        found["issue"] = episode.get("issue")
        return found
    red_since = episode.get("red_since") or commit
    if episode.get("issue"):
        found["issue"] = episode["issue"]
        return found
    if dry_run:
        return found
    marker, context = _marker(repo, branch), _context(red_since)
    existing = (maintenance._issues(gitea, repo, token, "open")
                + maintenance._issues(gitea, repo, token, "closed"))
    same = next((issue for issue in existing
                 if marker in (issue.get("body") or "") and context in (issue.get("body") or "")),
                None)
    if same is None:
        prior = next((issue["number"] for issue in existing
                      if marker in (issue.get("body") or "")), None)
        label = maintenance._label(gitea, repo, token, LABEL, "d73a4a",
                                   "Default-branch CI is failing; the owner fixes it")
        same = gitea(f"/repos/{repo}/issues", token, "POST",
                     {"title": f"Default branch {branch} CI is failing",
                      "body": _body(repo, branch, commit, red_since, failing, html_url, prior),
                      "labels": [label]})
        found["filed"] = True
    found["issue"] = same["number"]
    previous[STATE_KEY] = {"red_since": red_since, "issue": same["number"]}
    return found
