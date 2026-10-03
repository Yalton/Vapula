"""The worker prompt for a direct task. Unattended by design: the agent decides
and records its assumptions instead of asking."""

from __future__ import annotations

from messenger import naming

DIRECT_PROMPT = """You are working unattended on the repository {repo}, checked out at /workspace on its own branch.

Task from the owner:
{instruction}
{follow_ups}
Rules:
1. Never ask the owner a question and never wait for an answer. Nobody is watching live.
   When something is ambiguous, choose the most reasonable option, continue, and add one
   line describing that choice to `.fleet-assumptions.md` at the repository root.
2. cd /workspace. Do not delete it or change its remote. Write only inside it.
3. Add or update tests for the change. Run the project's verification command:
   {verify_command}
   Fix and re-run until it passes.
4. Do not commit, push, open a pull request, or use credentials. The controller verifies
   and publishes your work after you finish.
5. When done, report what you changed and the exact test command and result, then finish.
"""


EMPTY_REPO = "This is a new, empty repository created for this task. Build the project from scratch."
EXISTING_WORK = ("This repository was created for this task and already holds earlier work. "
                 "Build on it; do not start over.")

NEW_REPO_NOTE = """{opening}
Put the tests in a top-level `tests/` directory as `tests/test_*.py` files, and as your last step
run exactly the verification command above from /workspace; the controller runs that same command.
If you want a better repository name than {repo}, write `{request}` at the repository root:
{{"name": "short-lowercase-name", "description": "one sentence"}}. Names use lowercase letters,
digits and dashes, 3-50 characters.
"""


PREVIOUS_FAILURE = """
The previous attempt was not published because: {reason}
Avoid repeating that. Do not leave trailing whitespace or whitespace-only lines in files you write.
"""


def direct_prompt(*, repo, instruction, follow_ups, verify_command, new_repo=False,
                  existing_work=False, previous_failure=""):
    """*existing_work*: a created repository that an earlier attempt already pushed to.
    *previous_failure*: why the attempt before this one was refused, for a retry."""
    extra = ""
    if follow_ups:
        extra = "\nLater messages from the owner (newest last; they refine the task):\n" + "\n".join(
            f"- {text}" for text in follow_ups) + "\n"
    text = DIRECT_PROMPT.format(repo=repo, instruction=instruction, follow_ups=extra,
                                verify_command=verify_command)
    if new_repo:
        text = text.replace("checked out at /workspace on its own branch.",
                            "checked out at /workspace.") + "\n" + NEW_REPO_NOTE.format(
                                opening=EXISTING_WORK if existing_work else EMPTY_REPO,
                                repo=repo, request=naming.REQUEST_FILE)
    if previous_failure:
        text += PREVIOUS_FAILURE.format(reason=previous_failure[:500])
    return text
