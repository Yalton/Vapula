/** Local integration driver: real Vapula HTTP, Mailbox, and OpenCode v2 API. */
import assert from "node:assert/strict"
import { execFileSync } from "node:child_process"
import { Mailbox } from "./mailbox.js"
import { Presence } from "./presence.js"

const [baseURL, vapulaToken, openCodeSessionID, expectedID] = process.argv.slice(2)
const presence = new Presence({ baseURL, credential: "", repository: "yalt/watchtower" })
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
const output = execFileSync("opencode", ["api", "--standalone", "session.inbox.list",
  "--param", `sessionID=${openCodeSessionID}`], { encoding: "utf8" })
const inbox = JSON.parse(output).data
assert.equal(inbox.filter((item) => item.id === `msg_vapula_${expectedID.slice(3)}`).length, 1)
