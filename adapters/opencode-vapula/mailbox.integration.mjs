/** Local integration driver: real Vapula HTTP, Mailbox, and OpenCode v2 API. */
import assert from "node:assert/strict"
import { execFileSync } from "node:child_process"
import { Mailbox } from "./mailbox.js"
import { Presence } from "./presence.js"

// Each OpenCode step boots a private server, seconds on a loaded host. The test
// times each step from its progress line instead of the whole run.
const progress = (step) => process.stdout.write(`progress ${step}\n`)
const [baseURL, vapulaToken, openCodeSessionID, expectedID] = process.argv.slice(2)
// Presence's 5 s request timeout suits a plugin that polls again; here the first
// fetch also pays for loading undici on a loaded host, and the test's hang guard
// is the bound that matters.
const fetcher = (url, init) => fetch(url, { ...init, signal: AbortSignal.timeout(60_000) })
const presence = new Presence({ baseURL, credential: "", repository: "example-owner/watchtower", fetcher })
const request = presence.request.bind(presence)
let failAck = true
presence.request = async (...args) => {
  if (args[0].endsWith("/ack") && failAck) {
    failAck = false
    throw new Error("simulated lost acknowledgement")
  }
  return request(...args)
}
const client = { session: { async synthetic(input) {
  progress("session.synthetic")
  const output = execFileSync("opencode", ["api", "--standalone", "session.synthetic",
    "--param", `sessionID=${input.sessionID}`,
    "--data", JSON.stringify({ id: input.id, text: input.text,
      description: input.description, metadata: input.metadata,
      delivery: input.delivery, resume: false })], { encoding: "utf8" })
  return JSON.parse(output)
} } }
const mailbox = new Mailbox({ presence, client })
await assert.rejects(mailbox.poll(openCodeSessionID, { sessionToken: vapulaToken }),
  /lost acknowledgement/)
assert.equal((await request("/inbox", "GET", vapulaToken)).messages.length, 1)
await mailbox.poll(openCodeSessionID, { sessionToken: vapulaToken })
assert.equal((await request("/inbox", "GET", vapulaToken)).messages.length, 0)
progress("session.inbox.list")
const output = execFileSync("opencode", ["api", "--standalone", "session.inbox.list",
  "--param", `sessionID=${openCodeSessionID}`], { encoding: "utf8" })
const inbox = JSON.parse(output).data
assert.equal(inbox.filter((item) => item.id === `msg_vapula_${expectedID.slice(3)}`).length, 1)
progress("done")
