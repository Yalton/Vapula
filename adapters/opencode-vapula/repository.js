import { execFileSync } from "node:child_process"
import { readFileSync } from "node:fs"
import { homedir } from "node:os"
import { dirname, join } from "node:path"

export const DEFAULT_URL = "http://127.0.0.1:8800"

/**
 * A client-side setting, matching bridge.client_setting in
 * adapters/coordination-bridge/bridge.py: a non-empty environment variable,
 * else the last `NAME=value` line in $VAPULA_CLIENT_CONFIG (default
 * ~/.config/vapula/client.env), else *fallback*. Blank lines and `#` lines are
 * ignored, values are trimmed, an empty value is unset, and a missing or
 * unreadable file gives no values.
 */
export function clientSetting(name, fallback = "", env = process.env) {
  if (env[name]) return env[name]
  let text = ""
  try { text = readFileSync(env.VAPULA_CLIENT_CONFIG || join(homedir(), ".config", "vapula", "client.env"), "utf8") }
  catch { /* No client config: no values. */ }
  let found = ""
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim()
    const at = line.indexOf("=")
    if (!line || line.startsWith("#") || at < 0) continue
    if (line.slice(0, at).trim() === name) found = line.slice(at + 1).trim()
  }
  return found || fallback
}

// fleet.project.BEADS_DATABASE: beads-enroll's names (AlephNought, Ancilla_Suite)
// or an older lowercase one with -, at most 64 characters.
const BEADS_DATABASE = /^(?:[A-Za-z][A-Za-z0-9_]{0,63}|[a-z][a-z0-9_-]{0,63})$/

export function repositoryFromRemote(remote, allowedHost) {
  if (!allowedHost) return undefined  // No Gitea configured: the repository is unknown.
  let host, path
  try {
    const url = new URL(remote)
    host = url.hostname
    path = url.pathname
  } catch {
    const scp = remote.match(/^[^@]+@([^:]+):(.+)$/)
    if (!scp) return undefined
    host = scp[1]
    path = scp[2]
  }
  if (host.toLowerCase() !== allowedHost.toLowerCase()) return undefined
  const parts = path.replace(/^\//, "").replace(/\.git$/, "").split("/")
  if (parts.length !== 2 || parts.some((part) => !/^[A-Za-z0-9_.-]+$/.test(part))) return undefined
  return parts.join("/")
}

/**
 * The shared-server Beads database the checkout at *directory* uses, or undefined.
 *
 * Read from .beads/metadata.json at the checkout's top, or at the main
 * checkout's for a linked worktree, as bd finds it. Vapula shows a
 * repository's Beads from it only after finding it on the shared server.
 */
export function beadsDatabase(directory) {
  if (typeof directory !== "string" || !directory) return undefined
  let lines
  try {
    lines = execFileSync("git", ["rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"],
      { cwd: directory, encoding: "utf8", timeout: 2000, stdio: ["ignore", "pipe", "ignore"] }).split("\n")
  } catch { return undefined }
  if (lines.at(-1) === "") lines.pop()
  if (lines.length !== 2) return undefined
  for (const root of [lines[0], dirname(lines[1])]) {
    let metadata
    try { metadata = JSON.parse(readFileSync(join(root, ".beads", "metadata.json"), "utf8")) } catch { continue }
    if (!metadata || typeof metadata !== "object" || Array.isArray(metadata) || metadata.dolt_mode !== "server") {
      return undefined
    }
    const database = metadata.dolt_database
    return typeof database === "string" && BEADS_DATABASE.test(database) ? database : undefined
  }
  return undefined
}
