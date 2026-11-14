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


WORKFLOW_DIRS = (".gitea/workflows", ".github/workflows")


def declares_pytest(list_dir, read_file, log=None):
    """Whether a top-level dependency file mentions pytest; unknown counts as yes.

    *list_dir(path)* returns a Gitea contents listing ("" is the top level) and
    *read_file(path)* the file's text, or None when it is missing.
    """
    try:
        for entry in list_dir("") or []:
            name = entry.get("name") or entry.get("path", "")
            if entry.get("type") == "dir" and name == "requirements":
                return True  # requirements/*.txt: not inspected, assume declared
            if entry.get("type", "file") == "file" and PYTEST_DECLARATIONS.fullmatch(name):
                text = read_file(name)
                if text is None or "pytest" in text.lower():
                    return True
    except Exception as exc:  # noqa: BLE001 - outage: never hold on it
        if log:
            log(f"could not list dependency files ({exc.__class__.__name__}); not checked")
        return True
    return False


def workflow_files_problem(repo, ref, list_dir, read_file, declares=None, log=None,
                           actions_enabled=None):
    """Why no pull from *ref* of *repo* can ever report checks, or None.

    Shared by the scanner's pre-launch check and the handoff plan (vap-rvoz).
    *list_dir(path)* returns a Gitea contents listing and raises when the
    directory is absent; *read_file(path)* returns the text or None when it is
    missing. A workflow that cannot be fetched is given the benefit of the
    doubt: an outage must never hold work. *declares()* says whether the
    repository declares pytest (default: :func:`declares_pytest`).
    *actions_enabled()* returns the repository's Gitea ``has_actions`` flag:
    only an explicit False is a problem (vap-9hdt), since with Actions off a
    valid workflow file never runs.
    """
    if actions_enabled is not None:
        try:
            enabled = actions_enabled()
        except Exception as exc:  # noqa: BLE001 - outage: never hold on it
            enabled = None
            if log:
                log(f"could not read the repository's Actions setting "
                    f"({exc.__class__.__name__}); not checked")
        if enabled is False:
            return (f"{repo} has Gitea Actions turned off, so no pull request from it can "
                    "ever report checks; enable Actions in the repository settings")
    if declares is None:
        def declares():
            return declares_pytest(list_dir, read_file, log)
    found = False
    for directory in WORKFLOW_DIRS:
        try:
            entries = list_dir(directory)
        except Exception:  # noqa: BLE001 - absent directory is a 404
            continue
        for entry in entries or []:
            path = entry.get("path", "") if isinstance(entry, dict) else ""
            if not path.endswith((".yml", ".yaml")):
                continue
            found = True
            try:
                text = read_file(path)
            except Exception as exc:  # noqa: BLE001 - outage: never hold on it
                if log:
                    log(f"could not read {path} ({exc.__class__.__name__}); not checked")
                continue
            problem = workflow_problem(text) if text is not None else None
            if problem:
                return (f"{path} on {ref} {problem}, so Gitea cannot run its checks; "
                        "fix the workflow file")
            jobs = uninstalled_pytest_jobs(text) if text is not None else []
            if jobs and not declares():
                return (f"{path} on {ref} runs pytest in job {', '.join(jobs)} but no earlier "
                        "step installs it and the repository declares no pytest dependency, "
                        "so its checks can only fail; add a step such as `pip install pytest` "
                        "(or install the project's test requirements) before the test step")
    if not found:
        return (f"{repo} has no CI workflow under {' or '.join(WORKFLOW_DIRS)}, so no "
                "pull request from it can ever report checks")
    return None
