"""CI workflow syntax and test-dependency preflight for scanner claims."""

from __future__ import annotations

import re

def workflow_problem(text):
    """Why *text* cannot be an Actions workflow, or None.

    Structural only: whether its jobs can succeed is CI's business. PyYAML is
    used when installed; otherwise top-level ``on:`` and ``jobs:`` lines must
    exist, which still catches a file whose newlines are literal ``\\n``.
    """
    if not text.strip():
        return "is empty"
    if "\\n" in text and text.count("\n") <= 1:
        return "contains literal \\n sequences instead of line breaks"
    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml is None:
        if not re.search(r"^jobs\s*:", text, re.MULTILINE):
            return "has no top-level `jobs:`"
        if not re.search(r"""^(on|"on"|'on')\s*:""", text, re.MULTILINE):
            return "has no top-level `on:` trigger"
        return None
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return "is not valid YAML"
    if not isinstance(document, dict):
        return "is not a YAML mapping"
    if True not in document and "on" not in document:  # YAML 1.1 reads `on` as true
        return "has no top-level `on:` trigger"
    if not isinstance(document.get("jobs"), dict) or not document["jobs"]:
        return "has no top-level `jobs:`"
    return None


# Test-dependency preflight (vap-oad). Deliberately narrow: a job is flagged
# only when every step before its pytest call is known not to install
# anything. Any unrecognised command, action, container or runner label is
# given the benefit of the doubt, because it may install pytest.
INERT_ACTIONS = ("actions/checkout", "actions/setup-python", "actions/setup-node",
                 "actions/setup-go", "actions/cache", "actions/upload-artifact",
                 "actions/download-artifact")
INERT_COMMANDS = {"echo", "printf", "cd", "ls", "pwd", "git", "export", "mkdir", "cat",
                  "env", "printenv", "which", "true", "date", "uname", "whoami", "id",
                  "nproc", "df", "free", "hostname", "sleep", "set"}
STOCK_RUNNER = re.compile(r"ubuntu-(latest|\d+\.\d+)")
PYTEST_DECLARATIONS = re.compile(
    r"(requirements[^/]*\.txt|pyproject\.toml|setup\.cfg|setup\.py|Pipfile|tox\.ini|noxfile\.py)")


def _shell_commands(script):
    """Simple commands of a run script; None when it has shell syntax we do not model."""
    script = re.sub(r"\\\n", " ", script)
    commands = []
    for line in script.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if re.search(r"[`$(){}<>]|\|\|", line):
            return None  # substitutions, subshells, redirections, conditionals
        for part in re.split(r"&&|;|\|", line):
            words = part.split()
            while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", words[0]):
                words = words[1:]  # FOO=bar pytest
            if words:
                commands.append(words)
    return commands


def _runs_pytest(words):
    if words[0] in {"pytest", "py.test"}:
        return True
    return (words[0] in {"python", "python3"} and len(words) > 2
            and words[1] == "-m" and words[2] == "pytest")


def _is_inert(words):
    if words[0] in INERT_COMMANDS:
        return True
    return words[0] in {"python", "python3"} and words[1:] in (["--version"], ["-V"])


def job_runs_uninstalled_pytest(job):
    """Whether *job* (a parsed workflow job) calls pytest before anything could install it."""
    if not isinstance(job, dict) or "container" in job or not isinstance(job.get("steps"), list):
        return False
    runs_on = job.get("runs-on")
    labels = [runs_on] if isinstance(runs_on, str) else runs_on
    if not isinstance(labels, list) or not labels or not all(
            isinstance(label, str) and STOCK_RUNNER.fullmatch(label) for label in labels):
        return False  # a self-hosted or custom image may ship pytest
    for step in job["steps"]:
        if not isinstance(step, dict):
            return False
        if "uses" in step:
            action = str(step["uses"]).split("@", 1)[0].lower()
            if action in INERT_ACTIONS:
                continue
            return False
        if not isinstance(step.get("run"), str) or step.get("shell", "bash") not in {"bash", "sh"}:
            return False
        commands = _shell_commands(step["run"])
        if commands is None:
            return False
        for words in commands:
            if _runs_pytest(words):
                return True
            if not _is_inert(words):
                return False
    return False


def uninstalled_pytest_jobs(text):
    """Names of jobs in workflow *text* that run pytest without ever installing it."""
    try:
        import yaml
        document = yaml.safe_load(text)
    except Exception:  # noqa: BLE001 - no PyYAML or unparseable: not checked here
        return []
    jobs = document.get("jobs") if isinstance(document, dict) else None
    if not isinstance(jobs, dict):
        return []
    return [str(name) for name, job in jobs.items() if job_runs_uninstalled_pytest(job)]
