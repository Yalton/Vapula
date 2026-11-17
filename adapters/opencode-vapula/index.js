// OpenCode loads the server entrypoint for a package plugin. Presence belongs to
// each interactive CLI process, so the companion ./tui entrypoint owns it.
import { Plugin } from "@opencode/plugin"
import { BeadStore } from "./bead-claim.js"
import { runCommand } from "./handoff-client.js"
import { sessionApprovalTools } from "./approvals.js"

export default Plugin.define({
  id: "vapula.coordination.server",
  async setup(context) {
    // Shell calls run here, so this process records each session's claimed
    // Bead for the TUI entrypoint to report on its heartbeats.
    const beads = new BeadStore()
    await context.tool.hook("execute.after", (event) => {
      try { beads.record(event) } catch { /* Presence must never fail a tool call. */ }
    })
    // Interactive sessions may queue questions for the owner (approvals.js); strict
    // handoff sessions get none. An ordinary installation has no host write
    // authority, so it stops there.
    const strict = Boolean(process.env.VAPULA_HANDOFF_SOCKET && process.env.VAPULA_HANDOFF_TOKEN)
    await context.tool.transform(editor => {
      for (const tool of sessionApprovalTools()) editor.add(tool)
      if (!strict) return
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
          const result = await runCommand({ socketPath: process.env.VAPULA_HANDOFF_SOCKET,
            token: process.env.VAPULA_HANDOFF_TOKEN, sessionId, clientRef,
            command: input.command, signal: toolContext.signal })
          return { content: `exit ${result.exitCode}\n${result.output}`, metadata: { exit: result.exitCode } }
        },
      })
    })
  },
})
