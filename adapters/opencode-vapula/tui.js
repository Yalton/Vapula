import { Plugin } from "@opencode/plugin/tui"
import { readFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"
import { execFileSync } from "node:child_process"
import { Presence } from "./presence.js"
import { Mailbox } from "./mailbox.js"
import { repositoryFromRemote } from "./repository.js"

function repositoryFor(directory) {
  if (process.env.VAPULA_COORD_REPO) return process.env.VAPULA_COORD_REPO
  try {
    const remote = execFileSync("git", ["remote", "get-url", "origin"],
      { cwd: directory, encoding: "utf8", timeout: 2000, stdio: ["ignore", "pipe", "ignore"] }).trim()
    return repositoryFromRemote(remote, process.env.VAPULA_GITEA_HOST ?? "gitea.example")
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
    const baseURL = process.env.VAPULA_URL ?? "http://192.168.1.154:8800"
    const presence = new Presence({ baseURL, credential, version: context.app.version, repository: repositoryFor(
      context.location?.directory ?? context.data.location.default().directory) })
    const mailbox = new Mailbox({ presence, client: context.client,
      toast: (notice) => context.ui.toast.show(notice) })
    let closed = false
    let running = Promise.resolve()
    let timer
    const visibleIDs = () => {
      const tabs = context.ui.tabs.enabled() ? context.ui.tabs.list().map((tab) => tab.sessionID) : []
      const route = context.ui.router.current()
      if (route.type === "session") tabs.push(route.sessionID)
      return new Set(tabs)
    }
    const refresh = () => {
      clearTimeout(timer)
      running = running.then(async () => {
        if (closed) return
        const visible = visibleIDs()
        const route = context.ui.router.current()
        for (const id of visible) {
          const info = context.data.session.get(id)
          if (!info || info.parentID) continue
          const status = context.data.session.status(id) === "running" ? "working" : "idle"
          const model = route.type === "session" && route.sessionID === id
            ? context.ui.model.current() ?? info.model : info.model
          try {
            const registered = await presence.sync(id, model, status)
            await mailbox.poll(id, registered)
          }
          catch { /* The next heartbeat retries; this plugin never stops the agent. */ }
        }
        for (const id of [...presence.sessions.keys()]) {
          if (!visible.has(id)) await presence.remove(id)
        }
      }).catch(() => {}).finally(() => {
        clearTimeout(timer)
        if (!closed) timer = setTimeout(refresh, presence.nextHeartbeatDelay())
      })
    }
    const stopCreated = context.data.on("session.created", refresh)
    const stopStatus = context.data.on("session.status", refresh)
    const stopDeleted = context.data.on("session.deleted", refresh)
    refresh()
    return async () => {
      closed = true
      clearTimeout(timer)
      stopCreated()
      stopStatus()
      stopDeleted()
      await running
      await presence.close()
    }
  },
})
