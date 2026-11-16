import { Plugin } from "@opencode/plugin/tui"
import { readFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"
import { execFileSync } from "node:child_process"
import { createEffect, createRoot } from "solid-js"
import { Presence } from "./presence.js"
import { Mailbox } from "./mailbox.js"
import { DEFAULT_URL, beadsDatabase, clientSetting, repositoryFromRemote } from "./repository.js"
import { BeadStore } from "./bead-claim.js"
import { SessionOwnership } from "./session-ownership.js"
import { SessionTokens } from "./approvals.js"

function repositoryFor(directory) {
  if (process.env.VAPULA_COORD_REPO) return process.env.VAPULA_COORD_REPO
  try {
    const remote = execFileSync("git", ["remote", "get-url", "origin"],
      { cwd: directory, encoding: "utf8", timeout: 2000, stdio: ["ignore", "pipe", "ignore"] }).trim()
    return repositoryFromRemote(remote, clientSetting("VAPULA_GITEA_HOST"))
  } catch { /* Some sessions are outside Git; presence can have no repository. */ }
  return undefined
}

export default Plugin.define({
  id: "vapula.coordination.cli",
  setup(context) {
    const path = process.env.VAPULA_COORD_TOKEN_FILE ?? join(homedir(), ".config", "vapula", "coordination-token")
    let credential
    try { credential = readFileSync(path, "utf8").trim() } catch { return }
    if (!credential) return
    const baseURL = clientSetting("VAPULA_URL", DEFAULT_URL)
    const directory = context.location?.directory ?? context.data.location.default().directory
    const presence = new Presence({ baseURL, credential, version: context.app.version,
      repository: repositoryFor(directory), beadsDatabase: beadsDatabase(directory) })
    // The server entrypoint records each session's claimed Bead from its shell calls.
    const beads = new BeadStore()
    // The server entrypoint's ask_owner tools act as these sessions (approvals.js).
    const tokens = new SessionTokens(beads)
    const mailbox = new Mailbox({ presence, client: context.client,
      toast: (notice) => context.ui.toast.show(notice) })
    const ownership = new SessionOwnership()
    let closed = false
    let running = Promise.resolve()
    let timer
    const refresh = () => {
      if (closed) return
      clearTimeout(timer)
      // Sample the local route before awaiting any network operation. OpenCode
      // can show tabs from another TUI when both share its data directory.
      const route = context.ui.router.current()
      const selectedModel = route.type === "session" ? context.ui.model.current() : undefined
      const routeRootID = route.type === "session" ? context.data.session.root(route.sessionID) : undefined
      const tabs = context.ui.tabs.enabled() ? context.ui.tabs.list() : []
      const visible = ownership.visible(routeRootID, tabs)
      running = running.then(async () => {
        if (closed) return
        for (const id of visible) {
          if (!ownership.visited.has(id)) continue
          const info = context.data.session.get(id)
          if (!info || info.parentID) continue
          // Subagent sessions' claims are recorded against this root (bead-claim.js).
          for (const child of context.data.session.family?.(id) ?? []) {
            try { beads.link(typeof child === "string" ? child : child?.id, id) } catch { /* Next refresh retries. */ }
          }
          const status = context.data.session.status(id) === "running" ? "working" : "idle"
          const model = route.type === "session" && route.sessionID === id
            ? selectedModel ?? info.model : info.model
          try {
            const registered = await presence.sync(id, model, status, beads.get(id))
            try { tokens.set(id, baseURL, registered) } catch { /* Next heartbeat retries. */ }
            await mailbox.poll(id, registered)
          }
          catch { /* The next heartbeat retries; this plugin never stops the agent. */ }
        }
        for (const id of [...presence.sessions.keys()]) {
          if (ownership.visited.has(id)) continue
          tokens.clear(id)
          await presence.remove(id)
        }
      }).catch(() => {}).finally(() => {
        clearTimeout(timer)
        if (!closed) timer = setTimeout(refresh, presence.nextHeartbeatDelay())
      })
    }
    const stopCreated = context.data.on("session.created", refresh)
    const stopStatus = context.data.on("session.status", refresh)
    const stopDeleted = context.data.on("session.deleted", refresh)
    // A finished shell call may have claimed or closed a Bead; report it at once.
    const stopTool = context.data.on("session.tool.success", () => {
      for (const [id, session] of presence.sessions) {
        if (session.reportedBead !== beads.get(id)) return refresh()
      }
    })
    const stopRoute = createRoot((dispose) => {
      createEffect(refresh)
      return dispose
    })
    refresh()
    return async () => {
      closed = true
      stopRoute()
      clearTimeout(timer)
      stopCreated()
      stopStatus()
      stopDeleted()
      stopTool()
      await running
      for (const id of presence.sessions.keys()) tokens.clear(id)
      await presence.close()
    }
  },
})
