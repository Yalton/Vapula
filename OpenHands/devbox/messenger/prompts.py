"""The worker prompt for a direct task. Unattended by design: the agent decides
and records its assumptions instead of asking."""

from __future__ import annotations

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


def direct_prompt(*, repo, instruction, follow_ups, verify_command):
    extra = ""
    if follow_ups:
        extra = "\nLater messages from the owner (newest last; they refine the task):\n" + "\n".join(
            f"- {text}" for text in follow_ups) + "\n"
    return DIRECT_PROMPT.format(repo=repo, instruction=instruction, follow_ups=extra,
                                verify_command=verify_command)
