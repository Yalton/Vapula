// Client for the host's handoff broker (controller/vapula/handoff_broker.py).
//
// POST /run only admits a command: the broker checks the origin Bead with bd,
// then creates and starts a Docker writer, and answers before the command
// finishes. POST /result reports it. A loaded host can take minutes to admit:
// bd may take FLEET_BD_TIMEOUT (60 s), each ledger write may wait 30 s for the
// SQLite lock, and each of docker create, inspect and start may take 30 s.
//
// A broker that has not answered keeps working, so giving up would leave a
// writer the model never hears about. The runner deduplicates /run on
// (gate, clientRef) under the ledger's write lock, so the client instead asks
// again with the same clientRef: it returns the existing command, never a
// second writer. /result is read-only and is retried the same way. A 503 means
// the broker's ledger stayed locked past its busy timeout before any writer
// started, so it is retried too; every other non-200 answer is a refusal.
import { request } from "node:http"

export const REQUEST_TIMEOUT_MS = 90_000
// Longer than the broker's worst admission: lock waits, bd, and three Docker calls.
export const ADMISSION_BUDGET_MS = 300_000
// Only failures after the broker may have received the request are retried. A
// missing or refusing socket means no broker is running: say so at once.
const RETRYABLE = new Set(["ECONNRESET", "EPIPE"])

class TransientError extends Error {
  constructor(message, cause) {
    super(message, { cause })
    this.transient = true
  }
}

const cancelled = () => new Error("tool cancelled; supervised command remains tracked")

export function post({ socketPath, token, timeoutMs = REQUEST_TIMEOUT_MS }, path, body, signal) {
  return new Promise((resolve, reject) => {
    const payload = JSON.stringify(body)
    const call = request({ socketPath, path, method: "POST", timeout: timeoutMs, signal,
      headers: { Authorization: `Bearer ${token}`,
        "Content-Type": "application/json", "Content-Length": Buffer.byteLength(payload) } }, response => {
      let output = ""
      response.setEncoding("utf8")
      response.on("data", chunk => { output += chunk })
      response.on("error", error => reject(new TransientError("handoff broker response was cut off", error)))
      response.on("end", () => {
        let value
        try { value = JSON.parse(output) } catch (error) { return reject(error) }
        if (response.statusCode === 503) reject(new TransientError(value.error ?? "handoff broker is busy"))
        else if (response.statusCode !== 200) reject(new Error(value.error ?? "broker refused command"))
        else resolve(value)
      })
    })
    call.on("timeout", () => call.destroy(new TransientError("handoff broker timed out")))
    call.on("error", error => {
      if (signal?.aborted) reject(cancelled())
      else if (error.transient || RETRYABLE.has(error.code)) reject(error.transient ? error : new TransientError(
        `handoff broker dropped the request: ${error.message}`, error))
      else reject(error)
    })
    call.end(payload)
  })
}

export function pause(ms, signal) {
  return new Promise((resolve, reject) => {
    let timer
    const aborted = () => {
      clearTimeout(timer)
      reject(cancelled())
    }
    if (signal?.aborted) return aborted()
    timer = setTimeout(() => {
      signal?.removeEventListener("abort", aborted)
      resolve()
    }, ms)
    signal?.addEventListener("abort", aborted, { once: true })
  })
}

// Repeat one idempotent broker call while it may have been lost in transit and
// `deadline` holds.
async function patiently(options, path, body, signal, deadline) {
  for (;;) {
    try {
      return await post(options, path, body, signal)
    } catch (error) {
      if (!error.transient || options.now() >= deadline) throw error
    }
    await pause(options.retryMs, signal)
  }
}

/** Run one command through the broker and return its exit code and output. */
export async function runCommand({ sessionId, clientRef, command, signal, ...settings }) {
  const options = { timeoutMs: REQUEST_TIMEOUT_MS, budgetMs: ADMISSION_BUDGET_MS,
    pollMs: 250, retryMs: 1000, now: Date.now, ...settings }
  const base = { sessionId, clientRef }
  const admitBy = options.now() + options.budgetMs
  await patiently(options, "/run", { ...base, command }, signal, admitBy)
  for (;;) {
    // A gap in /result answers gets the same budget, counted from its start.
    const result = await patiently(options, "/result", base, signal,
      Math.max(admitBy, options.now() + options.budgetMs))
    if (result.state === "exited") return result
    // "uncertain" means an earlier /run with this clientRef is still between its
    // reservation and docker start. The runner never reissues a start, so after
    // the admission budget the command's start stays uncertain.
    if (result.state === "uncertain" && options.now() >= admitBy) {
      throw new Error("supervised command start is uncertain; it was not retried")
    }
    if (result.state !== "running" && result.state !== "uncertain") {
      throw new Error(`runner result is ${result.state}`)
    }
    await pause(options.pollMs, signal)
  }
}
