import assert from "node:assert/strict"
import { mkdtempSync, rmSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import test from "node:test"
import { BeadStore, claimedBead, failed, shellWords } from "./bead-claim.js"

const shell = (sessionID, command, metadata = { status: "completed", truncated: false, exit: 0 }) =>
  ({ tool: "shell", sessionID, agent: "build", messageID: "m", id: "c", input: { command },
     status: "completed", result: { content: [], metadata } })

function store(t) {
  const directory = mkdtempSync(join(tmpdir(), "vapula-bead-"))
  t.after(() => rmSync(directory, { recursive: true, force: true }))
  return new BeadStore(directory)
}

test("a claim naming exactly one Bead records it", () => {
  assert.equal(claimedBead("", "bd update vap-g7ff --claim"), "vap-g7ff")
  assert.equal(claimedBead("", "bd update --claim vap-g7ff"), "vap-g7ff")
  assert.equal(claimedBead("", "BD_ACTOR=me /usr/local/bin/bd update vap-g7ff --claim --json"), "vap-g7ff")
  assert.equal(claimedBead("", "bd update vap-a vap-b --claim"), "")
  assert.equal(claimedBead("", "bd update vap-g7ff --status in_progress"), "")
  assert.equal(claimedBead("", "bd show vap-g7ff"), "")
  // A value-taking flag consumes the next word, which is then no Bead ID.
  assert.equal(claimedBead("", "bd update --notes vap-x vap-g7ff --claim"), "vap-g7ff")
})

test("compound lines are split on shell separators and newlines", () => {
  for (const command of ["cd repo && bd update vap-g7ff --claim", "false || bd update vap-g7ff --claim",
    "git pull; bd update vap-g7ff --claim", "bd update vap-g7ff --claim | cat",
    "(bd update vap-g7ff --claim)", "echo start\nbd update vap-g7ff --claim",
    "bd update vap-g7ff \\\n  --claim"]) {
    assert.equal(claimedBead("", command), "vap-g7ff", command)
  }
  assert.equal(claimedBead("", "bd update vap-a --claim && bd update vap-b --claim"), "vap-b")
})

test("quoted, sudo and bash -c invocations are not plain bd calls", () => {
  for (const command of ["echo 'bd update vap-g7ff --claim'", "\"bd update vap-g7ff --claim\"",
    "sudo bd update vap-g7ff --claim", "bash -c 'bd update vap-g7ff --claim'",
    "git commit -m \"run bd update vap-g7ff --claim\"", "bd update 'vap-g7ff --claim",
    "# bd update vap-g7ff --claim"]) {
    assert.equal(claimedBead("", command), "", command)
  }
})

test("close or unclaim clears only the recorded Bead", () => {
  assert.equal(claimedBead("vap-g7ff", "bd close vap-g7ff --reason done"), "")
  assert.equal(claimedBead("vap-g7ff", "bd unclaim vap-g7ff"), "")
  assert.equal(claimedBead("vap-g7ff", "bd close vap-other"), "vap-g7ff")
  assert.equal(claimedBead("vap-g7ff", "bd close vap-a vap-g7ff"), "")
  assert.equal(claimedBead("vap-g7ff", "bd update vap-g7ff --claim && bd close vap-g7ff"), "")
})

test("the tokenizer follows Python shlex punctuation splitting", () => {
  assert.deepEqual(shellWords("a&&b;c|d (e) 'f g'\"h\""), ["a", "&&", "b", ";", "c", "|", "d", "(", "e", ")", "f gh"])
  assert.deepEqual(shellWords("echo \"a\\\"b\\c\""), ["echo", "a\"b\\c"])
  assert.equal(shellWords("echo 'open"), undefined)
})

test("failed, interrupted and unfinished shell calls are ignored", () => {
  assert.equal(failed(shell("s", "bd")), false)
  assert.equal(failed(shell("s", "bd", { status: "completed", exit: 1 })), true)
  assert.equal(failed(shell("s", "bd", { status: "completed", signal: "SIGTERM" })), true)
  assert.equal(failed(shell("s", "bd", { status: "completed", timeout: true })), true)
  assert.equal(failed(shell("s", "bd", { status: "running", shellID: "sh-1" })), true)
  assert.equal(failed({ ...shell("s", "bd"), status: "error", error: new Error("denied") }), true)
})

test("the store records per OpenCode session and clears with a matching close", (t) => {
  const beads = store(t)
  beads.record(shell("one", "bd update vap-a --claim"))
  beads.record(shell("two", "bd update vap-b --claim"))
  assert.equal(beads.get("one"), "vap-a")
  assert.equal(beads.get("two"), "vap-b")
  beads.record(shell("one", "bd close vap-b"))
  assert.equal(beads.get("one"), "vap-a")
  beads.record(shell("two", "bd close vap-b"))
  assert.equal(beads.get("two"), "")
  assert.equal(beads.get("one"), "vap-a")
  beads.record(shell("one", "bd update vap-c --claim", { status: "completed", exit: 1 }))
  assert.equal(beads.get("one"), "vap-a")
  beads.record({ ...shell("one", "bd update vap-c --claim"), tool: "read" })
  assert.equal(beads.get("one"), "vap-a")
  beads.record({ ...shell("one", "bd update vap-c --claim"), tool: "vapula_shell",
                 result: { content: [], metadata: { exit: 0 } } })
  assert.equal(beads.get("one"), "vap-c")
})

test("a subagent's claim counts for its root session", (t) => {
  const beads = store(t)
  beads.link("child", "root")
  assert.equal(beads.record(shell("child", "bd update vap-g7ff --claim")), "vap-g7ff")
  assert.equal(beads.get("root"), "vap-g7ff")
  assert.equal(beads.get("child"), "")
  // A later claim anywhere in the family replaces it; a close anywhere clears it.
  beads.link("other-child", "root")
  beads.record(shell("other-child", "bd update vap-next --claim"))
  assert.equal(beads.get("root"), "vap-next")
  beads.record(shell("child", "bd close vap-next"))
  assert.equal(beads.get("root"), "")
})

test("a claim made before the child was linked moves to the root", (t) => {
  const beads = store(t)
  beads.record(shell("child", "bd update vap-g7ff --claim"))
  beads.set("root", "vap-old")
  beads.link("child", "root")
  assert.equal(beads.get("root"), "vap-g7ff")
  assert.equal(beads.get("child"), "")
  beads.link("child", "root")
  assert.equal(beads.get("root"), "vap-g7ff")
  beads.link("root", "root")
  assert.equal(beads.rootOf("root"), "root")
})
