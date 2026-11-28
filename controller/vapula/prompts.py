"""The worker prompt for a direct task. Unattended by design: the agent decides
and records its assumptions instead of asking."""

from __future__ import annotations

from pathlib import Path

from vapula import naming


FEATURE_MAP = ".fleet/feature-map.md"

WORK_ORDER_MECHANISM = (
    "Use the mechanism the work order names. Never claim a platform or controller feature "
    "unless the repository or Vapula implements it. Vapula has no deploy path for other "
    "repositories. Route deployments through Jenkins."
)

COMPUTE_OFFLOAD_NOTE = (
    "Heavy commands (a full test suite, full build, or anything holding several cores for "
    "more than about a minute) can be offloaded to the compute pool with:\n"
    "  vapula run --wait 1800 -- COMMAND [ARGS...]\n"
    "Use it when the repository has `.vapula/run.toml` or needs only Python or .NET 8 "
    "(add `--requires python` or `--requires dotnet8`). Keep single-file checks local. "
    "Exit codes 69, 70, or 75 with a line starting `vapula run:` mean the pool failed or "
    "had no free host (not your command): retry once after 69 or 70, then run locally "
    "with few workers if the pool is unavailable."
)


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


def _fleet_instructions_block():
    from fleet import isolation
    extra = isolation.fleet_instructions()
    return f"\n{extra}\n" if extra else ""


def direct_prompt(*, repo, instruction, follow_ups, verify_command, new_repo=False,
                  existing_work=False, previous_failure="", workspace=None, compute_enabled=False):
    """*existing_work*: a created repository that an earlier attempt already pushed to.
    *previous_failure*: why the attempt before this one was refused, for a retry."""
    extra = ""
    if follow_ups:
        extra = "\nLater messages from the owner (newest last; they refine the task):\n" + "\n".join(
            f"- {text}" for text in follow_ups) + "\n"
    text = DIRECT_PROMPT.format(repo=repo, instruction=instruction, follow_ups=extra,
                                verify_command=verify_command)
    text += "\n" + WORK_ORDER_MECHANISM + "\n"
    if compute_enabled:
        text += "\n" + COMPUTE_OFFLOAD_NOTE + "\n"
    text += _fleet_instructions_block()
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
   Only if no safe assumption exists (any choice could do real harm or be costly to undo), stop:
   write the question the owner must answer, and what you tried, to `.fleet-needs-owner.md`, then
   finish. That bead's work is not committed; the owner gets the question and the next bead runs.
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


SKIPPED_BEADS = ("Skipped, waiting for the owner:\n{beads}"
                 "These beads were not built: their agent found no safe assumption. Do not make those decisions "
                 "yourself. If your bead depends on one, write that question to `.fleet-needs-owner.md` and "
                 "finish.\n")


def bead_prompt(*, repo, task_line, bead, n, total, done_titles, verify_command, new_repo,
                follow_ups, previous_failure, workspace=None, skipped=(), compute_enabled=False):
    """*skipped*: (title, question) of each earlier bead handed to the owner instead of built."""
    from vapula import plan
    done = ("Already done: " + "; ".join(done_titles) + "\n") if done_titles else ""
    if skipped:
        done += SKIPPED_BEADS.format(beads="".join(f"- {title}: {' '.join(question.split())[:300]}\n"
                                                   for title, question in skipped))
    extra = ("Messages from the owner (newest last):\n" + "\n".join(f"- {t}" for t in follow_ups) + "\n"
             if follow_ups else "")
    text = BEAD_PROMPT.format(repo=repo, task_line=task_line, n=n, total=total, title=bead["title"],
                              description=bead["description"], acceptance=bead["acceptance"], done=done,
                              follow_ups=extra, verify_command=verify_command, bead_file=plan.BEAD_FILE)
    text += "\n" + WORK_ORDER_MECHANISM + "\n"
    if compute_enabled:
        text += "\n" + COMPUTE_OFFLOAD_NOTE + "\n"
    text += _fleet_instructions_block()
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

{brief}{latest}
Read these files first; they are in `{context_dir}/` at the root of the checkout:
{files}
Write `{breakdown_file}` at the root of the checkout, as JSON:

{{"summary": "what you planned or changed, in one or two sentences",
 "questions": ["anything you must ask the owner before the plan can be final"],
 "epics": [{{"key": "short-key", "title": "Epic title", "description": "what this part delivers",
            "children": [{{"key": "another-key", "title": "Bead title (at most 80 characters)",
                          "description": "what to change, which files or modules",
                          "acceptance": "the command or check that proves it is done",
                          "priority": 2, "depends_on": ["key-of-a-bead-that-must-land-first"]}}]}}]}}

Keys are lowercase letters, digits and dashes, unique across the file; depends_on names other
child beads only. When you revise a breakdown, keep the keys of beads that stay. Each bead
must stand alone and be finishable in one session. At most {epics} epics, {children} beads
per epic and {total} beads in all; no other fields.
If you need answers first, ask them in "questions" (at most {questions}) and plan what you can;
the owner replies and you plan again with the answers.{concept}
Do not edit any other file, commit, push, or open a pull request.
"""

# Claude workers receive the prompt in one environment variable, which Linux caps at 128 KiB:
# everything that grows with the chat lives in files, and the prompt itself stays under this.
PROJECT_PROMPT_LIMIT = 64 * 1024
PROJECT_CONTEXT_DIR = ".fleet-planning"
PROJECT_CONTEXT_FILES = {
    "brief.md": "the owner's {label}",
    "spec.md": "the spec you wrote from the concept last time",
    "breakdown.json": "your current breakdown, to revise",
    "conversation.md": "the planning conversation so far, oldest first",
}


def project_planning_prompt(*, repo, kind, brief, latest, files):
    """A project planning turn's prompt, at most PROJECT_PROMPT_LIMIT bytes in UTF-8.

    *files*: the names in PROJECT_CONTEXT_DIR the controller wrote for this turn (the brief,
    spec, breakdown and conversation); *latest*: the owner's messages this turn answers.
    The brief and those messages are quoted inline only while the prompt stays under the
    limit; the files always hold them."""
    from vapula import plan
    label = "spec" if kind == "spec" else "concept"
    listed = "".join(f"- `{name}`: {PROJECT_CONTEXT_FILES[name].format(label=label)}\n" for name in files)
    concept = (f"\nThis is a concept, not a spec: also write `{plan.SPEC_FILE}`, a short Markdown spec "
               "of what will be built, and plan from it." if kind == "concept" else "")

    def render(brief_text, latest_text):
        return PROJECT_PLANNING_PROMPT.format(
            repo=repo, brief=brief_text, latest=latest_text, context_dir=PROJECT_CONTEXT_DIR, files=listed,
            breakdown_file=plan.BREAKDOWN_FILE, epics=plan.EPIC_LIMIT, children=plan.CHILD_LIMIT,
            total=plan.BEAD_TOTAL, questions=plan.QUESTION_LIMIT, concept=concept)

    inline_brief = f"The owner's {label}:\n<<<\n{brief}\n>>>\n"
    pointer_brief = f"The owner's {label} is in `{PROJECT_CONTEXT_DIR}/brief.md`.\n"
    inline_latest = ("\nThe owner's newest messages, which this turn answers:\n<<<\n" + "\n---\n".join(latest)
                     + "\n>>>\n" if latest else "")
    pointer_latest = (f"\nThe owner has replied; the newest messages are at the end of "
                      f"`{PROJECT_CONTEXT_DIR}/conversation.md`.\n" if latest else "")
    for brief_text, latest_text in ((inline_brief, inline_latest), (pointer_brief, inline_latest),
                                    (pointer_brief, pointer_latest)):
        prompt = render(brief_text, latest_text)
        if len(prompt.encode("utf-8")) <= PROJECT_PROMPT_LIMIT:
            return prompt
    raise ValueError("the planning prompt is over its size limit")  # the template alone never is
