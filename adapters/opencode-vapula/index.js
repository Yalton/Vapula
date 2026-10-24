// OpenCode loads the server entrypoint for a package plugin. Presence belongs to
// each interactive CLI process, so the companion ./tui entrypoint owns it.
import { Plugin } from "@opencode/plugin"
import { request } from "node:http"
import { BeadStore } from "./bead-claim.js"

function broker(path, body, signal) {
  return new Promise((resolve, reject) => {
    const payload = JSON.stringify(body)
    const call = request({ socketPath: process.env.VAPULA_HANDOFF_SOCKET,
      path, method: "POST", timeout: 10000, signal,
      headers: { Authorization: `Bearer ${process.env.VAPULA_HANDOFF_TOKEN}`,
        "Content-Type": "application/json", "Content-Length": Buffer.byteLength(payload) } }, response => {
      let output = ""
      response.setEncoding("utf8")
      response.on("data", chunk => { output += chunk })
      response.on("end", () => {
        try {
          const value = JSON.parse(output)
          if (response.statusCode !== 200) reject(new Error(value.error ?? "broker refused command"))
          else resolve(value)
        } catch (error) { reject(error) }
      })
    })
    call.on("timeout", () => call.destroy(new Error("handoff broker timed out")))
    call.on("error", reject)
    call.end(payload)
  })
}

function pause(ms, signal) {
  return new Promise((resolve, reject) => {
    let timer
    const aborted = () => {
      clearTimeout(timer)
      reject(new Error("tool cancelled; supervised command remains tracked"))
    }
    if (signal?.aborted) return aborted()
    timer = setTimeout(() => {
      signal?.removeEventListener("abort", aborted)
      resolve()
    }, ms)
    signal?.addEventListener("abort", aborted, { once: true })
  })
}

export default Plugin.define({
  id: "vapula.coordination.server",
  async setup(context) {
    // Shell calls run here, so this process records each session's claimed
    // Bead for the TUI entrypoint to report on its heartbeats.
    const beads = new BeadStore()
    await context.tool.hook("execute.after", (event) => {
      try { beads.record(event) } catch { /* Presence must never fail a tool call. */ }
    })
    // An ordinary presence-only installation has no host write authority.
    if (!process.env.VAPULA_HANDOFF_SOCKET || !process.env.VAPULA_HANDOFF_TOKEN) return
    await context.tool.transform(editor => {
      for (const id of ["bash", "shell", "edit", "apply_patch", "patch", "write"]) editor.remove(id)
      editor.add({
        name: "vapula_shell",
        description: "Run a shell command in the project through the supervised Vapula write runner. Use this for all project edits and commands. The command runs in /workspace; output and exit code are returned.",
        input: { type: "object", properties: { command: { type: "string" } },
          required: ["command"], additionalProperties: false },
        options: { codemode: false },
        execute: async (input, toolContext) => {
          const sessionId = toolContext.sessionID
          const clientRef = toolContext.id
          if (!sessionId || !clientRef) throw new Error("OpenCode did not supply a session and tool call ID")
          const base = { sessionId, clientRef }
          await broker("/run", { ...base, command: input.command }, toolContext.signal)
          for (;;) {
            const result = await broker("/result", base, toolContext.signal)
            if (result.state === "exited") {
              return { content: `exit ${result.exitCode}\n${result.output}`, metadata: { exit: result.exitCode } }
            }
            if (result.state !== "running") throw new Error(`runner result is ${result.state}`)
            await pause(250, toolContext.signal)
          }
        },
      })
    })
  },
})
