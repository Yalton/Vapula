"""The worker prompt for a direct task. Unattended by design: the agent decides
and records its assumptions instead of asking."""

from __future__ import annotations

from pathlib import Path

from vapula import naming


FEATURE_MAP = ".fleet/feature-map.md"


def feature_map_instruction(workspace):
    if workspace is not None and (Path(workspace) / FEATURE_MAP).is_file():
        return (f"\nRead `{FEATURE_MAP}` before reproducing or verifying behavior. "
                "Update it if you add or move a user-facing feature.\n")
    return ""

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
6. Leave proof in `.fleet-evidence/evidence.md`: the exact commands you ran and what
   you observed. Put any useful screenshots or short logs beside it in `.fleet-evidence/`.
   Keep at most five artifacts, each under 1 MiB. The controller keeps this proof
   out of the code commit and shows it on the pull request when one is opened.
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

CARRIED_WORK = """
An earlier run of this task stopped before its work was published. Its files are already in this
workspace as uncommitted changes. Check them with `git status` and `git diff`, keep what is done, and
finish the remaining work. Do not start over.
"""


def screenshot_instruction(attempt_id):
    """One capture location per execution attempt; planning never receives it."""
    return ("\nIf this task creates or changes a visual app, website, or interface, run it and open the "
            "rendered result in the installed browser. Capture a 1280x800 screenshot as PNG at "
            f"`/workspace/.fleet-cache/screenshots/{attempt_id}.png`. Create the directory first. "
            "Capture the actual running app, not a mockup. Report the screenshot result or any "
            "capture failure in your final message. This cache file is not part of the commit.\n")


def direct_prompt(*, repo, instruction, follow_ups, verify_command, new_repo=False,
                  existing_work=False, previous_failure="", workspace=None):
    """*existing_work*: a created repository that an earlier attempt already pushed to.
    *previous_failure*: why the attempt before this one was refused, for a retry."""
    extra = ""
    if follow_ups:
        extra = "\nLater messages from the owner (newest last; they refine the task):\n" + "\n".join(
            f"- {text}" for text in follow_ups) + "\n"
    text = DIRECT_PROMPT.format(repo=repo, instruction=instruction, follow_ups=extra,
                                verify_command=verify_command)
    text += feature_map_instruction(workspace)
    if new_repo:
        text = text.replace("checked out at /workspace on its own branch.",
                            "checked out at /workspace.") + "\n" + NEW_REPO_NOTE.format(
                                opening=EXISTING_WORK if existing_work else EMPTY_REPO,
                                repo=repo, request=naming.REQUEST_FILE)
    if previous_failure:
        text += PREVIOUS_FAILURE.format(reason=previous_failure[:500])
    return text


PLANNING_PROMPT = """You are planning work on the repository {repo}, checked out at /workspace.
{state}
Task from the owner:
{instruction}
{follow_ups}
Plan the fewest cohesive repository changes ("beads") needed. Each bead must be doable by
{builder} in one short session, leave the project working, and include its own inspection,
implementation, and verification. A simple file addition is one bead; put its checks in that
bead's acceptance criteria. Do not make separate beads just to inspect, test, verify, or wait.
The controller verifies each change, commits it, and pushes it. For an existing repository,
the controller opens the pull request after the final bead. Do not plan beads for staging,
committing, pushing, opening or merging a pull request, or leaving one open. If the owner asks
for those outcomes, plan the repository change that the controller will publish.
Read the repository first with the read, glob and grep tools. You are only planning: do not
change any project file, do not run commands or tests, and do not start on the work. This session
cannot edit project files or run a shell; the plan file is the only file you can write.
Never ask the owner a question.

Write the plan to `{plan_file}` at the repository root as JSON, then finish:
{{"beads": [{{"title": "short title", "description": "what to build and where",
  "acceptance": "what must be true or tested when it is done"}}]}}
"""

BEAD_PROMPT = """You are working unattended on the repository {repo}, checked out at /workspace.

Overall task: {task_line}
You are doing bead {n} of {total}: {title}
{description}
Done when: {acceptance}
{done}{follow_ups}
Rules:
1. Do only this bead. Never ask the owner a question and never wait for an answer. When something is
   ambiguous, choose the most reasonable option and add one line about it to `.fleet-assumptions.md`.
2. cd /workspace. Write only inside it. Do not commit, push, open or merge a pull request, or
   use credentials. The controller verifies and publishes the change after you finish.
3. Keep earlier work working. Put tests in a top-level `tests/` directory as `tests/test_*.py`, and as
   your last step run exactly: {verify_command}
   Do not leave trailing whitespace or whitespace-only lines.
4. If this bead is already fully done by earlier work, change nothing and write `{bead_file}`:
   {{"done_already": true, "why": "one sentence"}}
5. When done, report what you changed and the test result, then finish.
6. Leave proof in `.fleet-evidence/evidence.md`: the exact commands you ran and what
   you observed. Put any useful screenshots or short logs beside it in `.fleet-evidence/`.
   Keep at most five artifacts, each under 1 MiB. The controller keeps this proof
   out of the code commit and shows it on the pull request when one is opened.
"""


def planning_prompt(*, repo, instruction, follow_ups, existing_work, local=True):
    """The planner's prompt; *local* when the thread's beads run on a Local (small) model."""
    from vapula import plan
    state = ("This repository already holds earlier work for this task; plan only what the newest "
             "messages ask for.\n" if existing_work else "")
    extra = ("\nLater messages from the owner (newest last):\n" + "\n".join(f"- {t}" for t in follow_ups) + "\n"
             if follow_ups else "")
    return PLANNING_PROMPT.format(repo=repo, state=state, instruction=instruction, follow_ups=extra,
                                  plan_file=plan.PLAN_FILE,
                                  builder="a small coding model" if local else "a fresh coding agent")


def bead_prompt(*, repo, task_line, bead, n, total, done_titles, verify_command, new_repo,
                follow_ups, previous_failure, workspace=None):
    from vapula import plan
    done = ("Already done: " + "; ".join(done_titles) + "\n") if done_titles else ""
    extra = ("Messages from the owner (newest last):\n" + "\n".join(f"- {t}" for t in follow_ups) + "\n"
             if follow_ups else "")
    text = BEAD_PROMPT.format(repo=repo, task_line=task_line, n=n, total=total, title=bead["title"],
                              description=bead["description"], acceptance=bead["acceptance"], done=done,
                              follow_ups=extra, verify_command=verify_command, bead_file=plan.BEAD_FILE)
    text += feature_map_instruction(workspace)
    if new_repo and n == 1 and not done_titles:
        text += ("\nThe repository is new. If you want a better name than " + repo + ", write `"
                 + naming.REQUEST_FILE + "`: {\"name\": \"short-lowercase-name\", \"description\": \"one sentence\"}.\n")
    if previous_failure:
        text += PREVIOUS_FAILURE.format(reason=previous_failure[:500])
    return text


PROJECT_PLANNING_PROMPT = """You are planning a project in the repository {repo} for its owner. You do not build
anything: read the repository as much as you need, then break the work down into beads that
other agents will build one at a time, each in a fresh session that knows only its bead.

{brief}
{spec}{breakdown}{conversation}
Write `{breakdown_file}` at the root of the checkout, as JSON:

{{"summary": "what you planned or changed, in one or two sentences",
 "questions": ["anything you must ask the owner before the plan can be final"],
 "epics": [{{"key": "short-key", "title": "Epic title", "description": "what this part delivers",
            "children": [{{"key": "another-key", "title": "Bead title (at most 80 characters)",
                          "description": "what to change, which files or modules",
                          "acceptance": "the command or check that proves it is done",
                          "priority": 2, "depends_on": ["key-of-a-bead-that-must-land-first"]}}]}}]}}

Keys are lowercase letters, digits and dashes, unique across the file; depends_on names other
child beads only. Each bead must stand alone and be finishable in one session. At most
{epics} epics, {children} beads per epic and {total} beads in all; no other fields.
If you need answers first, ask them in "questions" (at most {questions}) and plan what you can;
the owner replies and you plan again with the answers.{concept}
Do not edit any other file, commit, push, or open a pull request.
"""


def project_planning_prompt(*, repo, kind, brief, spec, breakdown, conversation):
    """A project planning turn's prompt. *conversation*: (who, text) pairs, oldest first, where
    who is "owner" or "planner"; *breakdown*: the last valid one, or None."""
    import json as _json
    from vapula import plan
    label = "spec" if kind == "spec" else "concept"
    text = f"The owner's {label}:\n<<<\n{brief}\n>>>\n"
    written = (f"\nThe spec you wrote from the concept last time:\n<<<\n{spec}\n>>>\n"
               if kind == "concept" and spec else "")
    current = (f"\nYour current breakdown (revise it; keep the keys of beads that stay):\n"
               f"{_json.dumps({k: breakdown[k] for k in ('epics',)}, indent=1)}\n" if breakdown else "")
    talk = ("\nThe conversation so far (oldest first):\n"
            + "\n".join(f"- {who}: {said}" for who, said in conversation) + "\n" if conversation else "")
    concept = (f"\nThis is a concept, not a spec: also write `{plan.SPEC_FILE}`, a short Markdown spec "
               "of what will be built, and plan from it." if kind == "concept" else "")
    return PROJECT_PLANNING_PROMPT.format(
        repo=repo, brief=text, spec=written, breakdown=current, conversation=talk,
        breakdown_file=plan.BREAKDOWN_FILE, epics=plan.EPIC_LIMIT, children=plan.CHILD_LIMIT,
        total=plan.BEAD_TOTAL, questions=plan.QUESTION_LIMIT, concept=concept)
