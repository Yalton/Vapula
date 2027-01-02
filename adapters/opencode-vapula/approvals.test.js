import assert from "node:assert/strict"
import { mkdtempSync, readFileSync, statSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { test } from "node:test"
import { approvalTools, sessionApprovalTools, SessionTokens } from "./approvals.js"
import { BeadStore } from "./bead-claim.js"

function fixture(replies = {}) {
  const store = new BeadStore(mkdtempSync(join(tmpdir(), "vapula-approvals-")))
  const tokens = new SessionTokens(store)
  const calls = []
  const fetcher = async (url, init) => {
    const path = url.replace("http://vapula.test/api/v1/coordination", "")
    calls.push({ path, method: init.method, headers: init.headers, body: init.body })
    const [status, body] = replies[`${init.method} ${path.split("?")[0]}`] ?? [404, { error: "not found" }]
    return { status, ok: status < 300, json: async () => body }
  }
  const tools = Object.fromEntries(approvalTools({ tokens, fetcher }).map((tool) => [tool.name, tool]))
  return { store, tokens, calls, tools }
}

test("the token file is private, follows a subagent to its root and is cleared", () => {
  const { store, tokens } = fixture()
  tokens.set("ses-root", "http://vapula.test/", { sessionToken: "vcs-one" })
  const path = store.path("ses-root", "session")
  assert.equal(statSync(path).mode & 0o777, 0o600)
  assert.deepEqual(tokens.get("ses-root"), { baseURL: "http://vapula.test/", sessionToken: "vcs-one" })
  store.link("ses-child", "ses-root")
  assert.equal(tokens.get("ses-child").sessionToken, "vcs-one")
  const before = statSync(path).mtimeMs
  tokens.set("ses-root", "http://vapula.test/", { sessionToken: "vcs-one" })
  assert.equal(statSync(path).mtimeMs, before)
  tokens.set("ses-root", "http://vapula.test/", { sessionToken: "vcs-two" })
  assert.equal(JSON.parse(readFileSync(path, "utf8")).sessionToken, "vcs-two")
  tokens.clear("ses-root")
  assert.equal(tokens.get("ses-root"), undefined)
  assert.equal(tokens.get("ses-never"), undefined)
})

test("ask_owner uploads pictures, then queues the questions as the calling session", async () => {
  const { store, tokens, calls, tools } = fixture({
    "POST /approvals/images": [201, { id: "am-01" }],
    "POST /approvals": [201, { id: "ab-0a", items: ["ai-01", "ai-02"] }] })
  tokens.set("ses-root", "http://vapula.test", { sessionToken: "vcs-one" })
  const picture = join(store.directory, "shot.png")
  writeFileSync(picture, "png-bytes")
  const result = await tools.ask_owner.execute({ label: "combat-pass", questions: [
    { title: "Keep the flash?", body: "It reads well.\n\nTwo testers called it loud.", recommended: "keep",
      options: [{ key: "keep", label: "Keep" }, { key: "tone", label: "Tone down" }],
      images: [{ path: picture, alt: "the hit flash" }], hands: true },
    { title: "Boss name?" }] }, { sessionID: "ses-root" })
  assert.deepEqual(calls.map((call) => `${call.method} ${call.path}`),
    ["POST /approvals/images?alt=the+hit+flash", "POST /approvals"])
  assert.equal(calls[0].headers["Content-Type"], "image/png")
  assert.equal(calls[0].headers.Authorization, "Bearer vcs-one")
  assert.equal(String(calls[0].body), "png-bytes")
  const sent = JSON.parse(calls[1].body)
  assert.match(sent.clientRef, /^ask-[0-9a-f]{32}$/)
  assert.equal(sent.label, "combat-pass")
  assert.deepEqual(sent.items, [
    { title: "Keep the flash?", body: ["It reads well.", "Two testers called it loud."],
      options: [{ key: "keep", label: "Keep", rec: true }, { key: "tone", label: "Tone down", rec: false }],
      hands: true, images: ["am-01"] },
    { title: "Boss name?", body: [], options: [], hands: false, images: [] }])
  assert.match(result.content, /Queued 2 questions for the owner as batch ab-0a/)
  assert.ok(result.content.includes("a bot puts the question on its Orca item; a worker asks the bot that started it; a session outside Orca asks in its own chat; a background agent in Paperclip hands it to the Paperclip Orchestrator.") && !result.content.includes("Vapula Inbox"))
  assert.deepEqual(result.metadata, { batchId: "ab-0a", itemIds: ["ai-01", "ai-02"], clientRef: sent.clientRef })
})

test("ask_owner refuses bad input before anything is sent", async () => {
  const { store, tokens, calls, tools } = fixture()
  tokens.set("ses-root", "http://vapula.test", { sessionToken: "vcs-one" })
  const big = join(store.directory, "big.png")
  writeFileSync(big, Buffer.alloc(4 * 1024 * 1024 + 1))
  const ask = (questions) => tools.ask_owner.execute({ questions }, { sessionID: "ses-root" })
  await assert.rejects(ask([]), /at least one question/)
  await assert.rejects(ask([{ title: "t", options: [{ key: "a", label: "A" }], recommended: "b" }]), /recommended/)
  await assert.rejects(ask([{ title: "t", images: [{ path: "shot.png" }] }]), /must be absolute/)
  await assert.rejects(ask([{ title: "t", images: [{ path: join(store.directory, "none.png") }] }]), /cannot read/)
  await assert.rejects(ask([{ title: "t" }, { title: "u", images: [{ path: big }] }]), /question 2: .* larger than 4 MiB/)
  assert.deepEqual(calls, [])
})

test("check_answers reads one batch or all, and mark_acted records what was done", async () => {
  const batch = { id: "ab-0a", answered: false, items: [
    { id: "ai-01", title: "Keep the flash?", answer: "keep", answerLabel: "Keep", note: "obviously", acted: null },
    { id: "ai-02", title: "Boss name?", answer: null, note: "", acted: null }] }
  const { tokens, calls, tools } = fixture({ "GET /approvals/ab-0a": [200, batch],
    "GET /approvals": [200, { batches: [] }], "POST /approvals/items/ai-01/acted": [200, {}],
    "POST /approvals/items/ai-3c950010763d-0/acted": [200, {}] })
  tokens.set("ses-root", "http://vapula.test", { sessionToken: "vcs-one" })
  const context = { sessionID: "ses-root" }
  const one = await tools.check_answers.execute({ batch_id: "ab-0a" }, context)
  assert.match(one.content, /Batch ab-0a \(1 of 2 answered/)
  assert.match(one.content, /1\. \[ai-01\] Keep the flash\?\n   Answer: Keep \(key keep\)\n   Owner's note: obviously/)
  assert.match(one.content, /2\. \[ai-02\] Boss name\?\n   Not answered yet\./)
  assert.match((await tools.check_answers.execute({}, context)).content, /No questions of yours/)
  await assert.rejects(tools.check_answers.execute({ batch_id: "../sessions" }, context), /batch id/)
  const acted = await tools.mark_acted.execute({ item_id: "ai-01", text: " kept it " }, context)
  assert.equal(acted.content, "Recorded for the owner on ai-01: kept it")
  assert.deepEqual(JSON.parse(calls.at(-1).body), { text: "kept it" })
  await assert.rejects(tools.mark_acted.execute({ item_id: "ai-01", text: " " }, context), /what you did/)
  await assert.rejects(tools.mark_acted.execute({ item_id: "ab-0a", text: "x" }, context), /question id/)
  // Ids from before vap-fc8t carry a one-digit suffix; batches asked then still hold them.
  const old = await tools.mark_acted.execute({ item_id: "ai-3c950010763d-0", text: "done" }, context)
  assert.equal(old.content, "Recorded for the owner on ai-3c950010763d-0: done")
  await assert.rejects(tools.mark_acted.execute({ item_id: "ai-3c950010763d-12", text: "x" }, context), /question id/)
})

test("expired and dismissed questions read plainly, and withdraw_questions takes a batch back", async () => {
  const batch = { id: "ab-0b", expired: true, answered: false, items: [
    { id: "ai-01", title: "One?", answer: null, note: "yes", acted: null },
    { id: "ai-02", title: "Two?", answer: null, note: "", dismissed: true, acted: null },
    { id: "ai-03", title: "Three?", answer: null, note: "", acted: null }] }
  const { tokens, calls, tools } = fixture({ "GET /approvals/ab-0b": [200, batch],
    "POST /approvals/ab-0b/withdraw": [200, { ok: true }] })
  tokens.set("ses-root", "http://vapula.test", { sessionToken: "vcs-one" })
  const context = { sessionID: "ses-root" }
  const read = (await tools.check_answers.execute({ batch_id: "ab-0b" }, context)).content
  assert.match(read, /Batch ab-0b \(expired with 2 of 3 answered; ask again if you still need the rest\)/)
  assert.match(read, /\[ai-02\] Two\?\n   The owner dismissed this without answering; nothing to act on\./)
  assert.match(read, /\[ai-03\] Three\?\n   Not answered\.\n/)
  const done = await tools.withdraw_questions.execute({ batch_id: "ab-0b" }, context)
  assert.equal(done.content, "Withdrew batch ab-0b; it has left the owner's Inbox.")
  assert.deepEqual([calls.at(-1).method, calls.at(-1).path], ["POST", "/approvals/ab-0b/withdraw"])
  await assert.rejects(tools.withdraw_questions.execute({ batch_id: "ab-0c" }, context), /Vapula refused/)
  await assert.rejects(tools.withdraw_questions.execute({ batch_id: "nope" }, context), /batch id/)
})

test("a session Vapula does not know, and a refusal, are reported in plain words", async () => {
  const { tokens, calls, tools } = fixture({ "GET /approvals": [401, { error: "invalid token" }],
    "POST /approvals": [400, { error: "title is required" }] })
  await assert.rejects(tools.check_answers.execute({}, { sessionID: "ses-unseen" }), /not registered with Vapula yet/)
  assert.deepEqual(calls, [])
  tokens.set("ses-root", "http://vapula.test", { sessionToken: "vcs-stale" })
  await assert.rejects(tools.check_answers.execute({}, { sessionID: "ses-root" }), /not registered with Vapula yet/)
  await assert.rejects(tools.ask_owner.execute({ questions: [{}] }, { sessionID: "ses-root" }),
    /Vapula refused: title is required/)
})

test("an empty recommended means none", async () => {
  const { tokens, calls, tools } = fixture({ "POST /approvals": [201, { id: "ab-0a", items: ["ai-01"] }] })
  tokens.set("ses-root", "http://vapula.test", { sessionToken: "vcs-one" })
  await tools.ask_owner.execute({ questions: [{ title: "Pilot check?", recommended: "" }] }, { sessionID: "ses-root" })
  assert.deepEqual(JSON.parse(calls[0].body).items[0].options, [])
})

test("strict handoff sessions get no question tools", () => {
  const names = (env) => sessionApprovalTools(env).map((tool) => tool.name)
  const loaded = sessionApprovalTools({}), byName = Object.fromEntries(loaded.map((t) => [t.name, t]))
  const rule = "a bot puts the question on its Orca item; a worker asks the bot that started it; a session outside Orca asks in its own chat; a background agent in Paperclip hands it to the Paperclip Orchestrator."
  assert.deepEqual(loaded.map((t) => t.name), ["ask_owner", "check_answers", "withdraw_questions", "mark_acted"])
  assert.ok(byName.ask_owner.description.includes(rule) && !byName.ask_owner.description.includes("Vapula Inbox") && !byName.withdraw_questions.description.includes("ask those again with ask_owner"))
  assert.deepEqual(names({ VAPULA_HANDOFF_SOCKET: "/run/vapula/s", VAPULA_HANDOFF_TOKEN: "t" }), [])
})
