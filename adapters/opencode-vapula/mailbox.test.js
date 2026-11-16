import assert from "node:assert/strict"
import { test } from "node:test"
import { Mailbox } from "./mailbox.js"

test("peer mail enters the queued OpenCode inbox before Vapula is acknowledged", async () => {
  const calls = []
  const message = { messageId: "cm-aabbcc", from: { agentId: "peer", sessionId: "cs-123" },
    repository: "example-owner/project", body: "Inspect the parser", priority: "urgent" }
  const presence = { repository: "example-owner/project",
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
  const mailbox = new Mailbox({ presence: { repository: "example-owner/project",
    async request(path) {
      calls.push(path)
      return { messages: [{ messageId: "cm-ab", from: { agentId: "peer", sessionId: "cs-123" },
        repository: "example-owner/project", body: "Hello", priority: "normal" }] }
    } },
    client: { session: { async synthetic() { throw new Error("unavailable") } } } })
  await assert.rejects(mailbox.poll("ses-abc", { sessionToken: "token" }))
  assert.deepEqual(calls, ["/inbox"])
})

function mailFixture(repository, messageRepository) {
  const calls = []
  const presence = { repository,
    async request(path) {
      calls.push(path)
      return path === "/inbox" ? { messages: [{ messageId: "cm-dd", from: { agentId: "peer", sessionId: "cs-1" },
        repository: messageRepository, body: "Hi", priority: "normal" }] } : {}
    } }
  const texts = []
  const client = { session: { async synthetic(input) { texts.push(input.text); return {} } } }
  return { calls, texts, mailbox: new Mailbox({ presence, client }) }
}

test("a session with no repository still polls its inbox", async () => {
  const { calls, mailbox } = mailFixture(undefined, "example-owner/project")
  await mailbox.poll("ses-abc", { sessionToken: "t" })
  assert.deepEqual(calls, ["/inbox", "/messages/cm-dd/ack"])
})

test("null or empty message repository renders as no repository", async () => {
  for (const repo of [null, "", undefined]) {
    const { texts, mailbox } = mailFixture(undefined, repo)
    await mailbox.poll("ses-abc", { sessionToken: "t" })
    assert.match(texts[0], /in no repository\./)
    assert.doesNotMatch(texts[0], /null|undefined/)
  }
})

test("Vapula's own notice, sent from no session, is admitted without a session id", async () => {
  const texts = []
  const mailbox = new Mailbox({ presence: { async request(path) {
    return path === "/inbox" ? { messages: [{ messageId: "cm-ee", from: { agentId: "vapula:owner", sessionId: null },
      repository: "example-owner/project", body: "The owner answered batch ab-01.", priority: "normal" }] } : {}
  } }, client: { session: { async synthetic(input) { texts.push(input.text) } } } })
  await mailbox.poll("ses-abc", { sessionToken: "token" })
  assert.match(texts[0], /^Peer message from vapula:owner in example-owner\/project\./)
})
