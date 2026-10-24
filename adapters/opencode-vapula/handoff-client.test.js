import assert from "node:assert/strict"
import { mkdtempSync, rmSync } from "node:fs"
import { createServer } from "node:http"
import { tmpdir } from "node:os"
import { join } from "node:path"
import test from "node:test"
import { ADMISSION_BUDGET_MS, REQUEST_TIMEOUT_MS, runCommand } from "./handoff-client.js"

const TOKEN = "t".repeat(32)

// A broker that admits like HandoffRunner.admit: one writer per clientRef, and
// a repeated /run returns the existing command. `delays` holds how long each
// successive request to a path waits before answering; the admission itself
// happens at once, as the real broker keeps working after a client leaves.
async function fakeBroker(t, { delays = {}, results = [] } = {}) {
  const directory = mkdtempSync(join(tmpdir(), "vapula-broker-"))
  const socketPath = join(directory, "handoff.sock")
  const writers = new Map()
  const calls = { "/run": 0, "/result": 0 }
  const timers = new Set()
  const server = createServer((request, response) => {
    let body = ""
    request.on("data", chunk => { body += chunk })
    request.on("end", () => {
      const data = JSON.parse(body)
      const index = calls[request.url]++
      let value
      if (request.headers.authorization !== `Bearer ${TOKEN}`) value = [401, { error: "unauthorized" }]
      else if (request.url === "/run") {
        const old = writers.get(data.clientRef)
        if (old && old !== data.command) value = [409, { error: "clientRef already used for another command" }]
        else {
          if (!old) writers.set(data.clientRef, data.command)
          value = [200, { clientRef: data.clientRef, state: "start_issued", created: !old }]
        }
      } else {
        value = [200, results[Math.min(index, results.length - 1)] ??
          { state: "exited", exitCode: 0, output: "done\n" }]
      }
      const delay = delays[request.url]?.[index] ?? 0
      const timer = setTimeout(() => {
        timers.delete(timer)
        if (response.destroyed) return
        response.writeHead(value[0], { "Content-Type": "application/json" })
        response.end(JSON.stringify(value[1]))
      }, delay)
      timers.add(timer)
    })
  })
  await new Promise(resolve => server.listen(socketPath, resolve))
  t.after(async () => {
    for (const timer of timers) clearTimeout(timer)
    server.closeAllConnections()
    await new Promise(resolve => server.close(resolve))
    rmSync(directory, { recursive: true, force: true })
  })
  return { socketPath, writers, calls, server }
}

const call = (broker, extra = {}) => runCommand({ socketPath: broker.socketPath, token: TOKEN,
  sessionId: "ses_1", clientRef: "call_1", command: "make test",
  timeoutMs: 200, budgetMs: 5000, pollMs: 1, retryMs: 1, ...extra })

test("the default wait covers a broker that admits for longer than 10 s", () => {
  // bd's 60 s default alone exceeds the old 10 s limit.
  assert.ok(REQUEST_TIMEOUT_MS >= 60_000)
  assert.ok(ADMISSION_BUDGET_MS >= 240_000)
})

test("a broker slower than one request's timeout is asked again with the same clientRef", async t => {
  // The first answer comes after the client gave up; the writer already started.
  const broker = await fakeBroker(t, { delays: { "/run": [1000] } })
  const result = await call(broker)
  assert.equal(result.exitCode, 0)
  assert.equal(result.output, "done\n")
  assert.equal(broker.calls["/run"], 2)
  assert.deepEqual([...broker.writers], [["call_1", "make test"]])
})

test("a broker that answers slowly but within the timeout is asked once", async t => {
  const broker = await fakeBroker(t, { delays: { "/run": [150], "/result": [150] } })
  const result = await call(broker, { timeoutMs: 1000 })
  assert.equal(result.exitCode, 0)
  assert.deepEqual(broker.calls, { "/run": 1, "/result": 1 })
})

test("a slow /result is retried while the command keeps running", async t => {
  const broker = await fakeBroker(t, { delays: { "/result": [0, 1000] }, results: [
    { state: "running" }, { state: "running" }, { state: "exited", exitCode: 3, output: "x" }] })
  const result = await call(broker)
  assert.equal(result.exitCode, 3)
  assert.equal(broker.calls["/result"], 3)
  assert.equal(broker.writers.size, 1)
})

test("a start still uncertain after the admission budget fails without a second writer", async t => {
  const broker = await fakeBroker(t, { results: [{ state: "uncertain" }] })
  await assert.rejects(call(broker, { budgetMs: 50 }), /start is uncertain; it was not retried/)
  assert.equal(broker.calls["/run"], 1)
})

test("a broker that never answers fails once the admission budget is spent", async t => {
  const broker = await fakeBroker(t, { delays: { "/run": Array(100).fill(10_000) } })
  await assert.rejects(call(broker, { timeoutMs: 50, budgetMs: 120 }), /handoff broker timed out/)
  assert.ok(broker.calls["/run"] >= 2)
  assert.equal(broker.writers.size, 1)
})

test("a refusal is final and is not retried", async t => {
  const broker = await fakeBroker(t)
  broker.writers.set("call_1", "other command")
  await assert.rejects(call(broker), /clientRef already used for another command/)
  assert.equal(broker.calls["/run"], 1)
})

test("cancelling the tool stops the wait without retrying", async t => {
  const broker = await fakeBroker(t, { delays: { "/run": [10_000] } })
  const controller = new AbortController()
  setTimeout(() => controller.abort(), 50)
  await assert.rejects(call(broker, { timeoutMs: 5000, signal: controller.signal }),
    /tool cancelled; supervised command remains tracked/)
  assert.equal(broker.calls["/run"], 1)
})

test("a broker that is not running fails at once without retrying", async () => {
  const directory = mkdtempSync(join(tmpdir(), "vapula-broker-"))
  try {
    const started = Date.now()
    await assert.rejects(runCommand({ socketPath: join(directory, "handoff.sock"), token: TOKEN,
      sessionId: "ses_1", clientRef: "call_1", command: "true", retryMs: 1000 }), { code: "ENOENT" })
    assert.ok(Date.now() - started < 1000)
  } finally { rmSync(directory, { recursive: true, force: true }) }
})

test("a connection dropped mid-request is retried with the same clientRef", async t => {
  const broker = await fakeBroker(t)
  let dropped = false
  const original = broker.server.listeners("request")[0]
  broker.server.removeAllListeners("request")
  broker.server.on("request", (request, response) => {
    if (request.url === "/run" && !dropped) {
      dropped = true
      request.on("end", () => request.socket.destroy())
      request.resume()
      return
    }
    original(request, response)
  })
  const result = await call(broker)
  assert.equal(result.exitCode, 0)
  assert.ok(dropped)
  assert.equal(broker.calls["/run"], 1)
})

test("a busy ledger (503) is retried with the same clientRef", async t => {
  const broker = await fakeBroker(t)
  let busy = 2
  const original = broker.server.listeners("request")[0]
  broker.server.removeAllListeners("request")
  broker.server.on("request", (request, response) => {
    if (request.url === "/run" && busy > 0) {
      busy--
      request.resume()
      request.on("end", () => {
        response.writeHead(503, { "Content-Type": "application/json" })
        response.end(JSON.stringify({ error: "runner ledger is busy; retry with the same clientRef" }))
      })
      return
    }
    original(request, response)
  })
  const result = await call(broker)
  assert.equal(result.exitCode, 0)
  assert.equal(busy, 0)
  assert.deepEqual([...broker.writers], [["call_1", "make test"]])
})
