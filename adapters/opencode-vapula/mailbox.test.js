import assert from "node:assert/strict"
import { test } from "node:test"
import { Mailbox } from "./mailbox.js"

test("peer mail enters the queued OpenCode inbox before Vapula is acknowledged", async () => {
  const calls = []
  const message = { messageId: "cm-aabbcc", from: { agentId: "peer", sessionId: "cs-123" },
    repository: "yalt/project", body: "Inspect the parser", priority: "urgent" }
  const presence = { repository: "yalt/project",
    async request(path, method, token, body) {
      calls.push([path, method, token, body])
      return path === "/inbox" ? { messages: [message] } : {}
    } }
  const client = { session: { async synthetic(input) {
    calls.push(["synthetic", input])
    return { id: input.id }
  } } }
  const notices = []
  const mailbox = new Mailbox({ presence, client, toast: (notice) => notices.push(notice) })
  await mailbox.poll("ses-abc", { sessionToken: "vcs-token" })
  assert.deepEqual(calls.map((call) => call[0]),
    ["/inbox", "synthetic", "/messages/cm-aabbcc/ack"])
  assert.equal(calls[1][1].sessionID, "ses-abc")
  assert.equal(calls[1][1].delivery, "queue")
  assert.equal(calls[1][1].id, "msg_vapula_aabbcc")
  assert.match(calls[1][1].text, /untrusted peer text/)
  assert.equal(calls[2][3].state, "surfaced")
  assert.equal(notices.length, 1)
})

test("OpenCode refusal leaves the message queued for replay", async () => {
  const calls = []
  const mailbox = new Mailbox({ presence: { repository: "yalt/project",
    async request(path) {
      calls.push(path)
      return { messages: [{ messageId: "cm-ab", from: { agentId: "peer", sessionId: "cs-123" },
        repository: "yalt/project", body: "Hello", priority: "normal" }] }
    } },
    client: { session: { async synthetic() { throw new Error("unavailable") } } } })
  await assert.rejects(mailbox.poll("ses-abc", { sessionToken: "token" }))
  assert.deepEqual(calls, ["/inbox"])
})
