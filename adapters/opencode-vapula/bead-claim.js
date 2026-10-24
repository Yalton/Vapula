/**
 * The Bead an OpenCode session claimed, learned from its successful shell
 * calls. Detection matches adapters/coordination-bridge/hook.py: only a plain
 * `bd update <id> --claim` naming one Bead records it, and a `bd close` or
 * `bd unclaim` naming that Bead clears it.
 */
import { createHash } from "node:crypto"
import { mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from "node:fs"
import { homedir } from "node:os"
import { basename, join } from "node:path"

export const BEAD_ID = /^[A-Za-z][A-Za-z0-9_.-]*-[A-Za-z0-9_.]+$/
// bd flags that take no value; any other flag without "=" consumes the next word.
const BD_SWITCHES = new Set(["--allow-empty-description", "--claim", "--ephemeral", "--force", "-f", "-h",
  "--help", "--history", "--no-history", "--persistent", "--stdin", "--global", "--ignore-schema-skew",
  "--json", "--no-color", "-q", "--quiet", "--readonly", "--sandbox", "-v", "--verbose",
  "--claim-next", "--continue", "--no-auto", "--suggest-next"])
// OpenCode v2 names its shell tool "shell"; strict handoff mode replaces it with vapula_shell.
const SHELL_TOOLS = new Set(["shell", "bash", "vapula_shell"])
const PUNCTUATION = "();<>|&"
const WHITESPACE = " \t\r\n"

/**
 * Split a shell line into words as Python's
 * shlex.shlex(posix=True, punctuation_chars=True, whitespace_split=True) does.
 * Returns undefined for an unterminated quote or escape.
 */
export function shellWords(text) {
  const words = []
  const pushback = []
  let index = 0
  let state = " "
  let token = ""
  let quoted = false
  let escaped = " "
  const read = () => pushback.length ? pushback.pop() : text[index++] ?? ""
  const skipLine = () => {
    const end = text.indexOf("\n", index)
    index = end < 0 ? text.length : end + 1
  }
  for (;;) {
    const char = read()
    let emit = false
    if (state === " ") {
      if (!char) break
      if (WHITESPACE.includes(char)) emit = token !== "" || quoted
      else if (char === "#") skipLine()
      else if (char === "\\") { escaped = "a"; state = char }
      else if (PUNCTUATION.includes(char)) { token = char; state = "c" }
      else if (char === "'" || char === '"') state = char
      else { token = char; state = "a" }
    } else if (state === "'" || state === '"') {
      quoted = true
      if (!char) return undefined
      if (char === state) state = "a"
      else if (char === "\\" && state === '"') { escaped = state; state = char }
      else token += char
    } else if (state === "\\") {
      if (!char) return undefined
      // Within double quotes only the quote itself or a backslash is escaped.
      if (escaped === '"' && char !== "\\" && char !== escaped) token += "\\"
      token += char
      state = escaped
    } else {
      if (!char) { state = undefined; emit = true }
      else if (WHITESPACE.includes(char)) { state = " "; emit = token !== "" || quoted }
      else if (char === "#") { skipLine(); state = " "; emit = token !== "" || quoted }
      else if (state === "c") {
        if (PUNCTUATION.includes(char)) token += char
        else { pushback.push(char); state = " "; emit = true }
      } else if (char === "'" || char === '"') state = char
      else if (char === "\\") { escaped = "a"; state = char }
      else if (!PUNCTUATION.includes(char)) token += char
      else { pushback.push(char); state = " "; emit = token !== "" || quoted }
    }
    if (emit) {
      if (token !== "" || quoted) words.push(token)
      token = ""
      quoted = false
      if (state === undefined) break
    }
  }
  return words
}

/** Each plain bd invocation in a shell line as { name, ids, flags }. */
export function bdCommands(command) {
  // A newline separates commands like ";" (inside quotes it only edits a value).
  const words = shellWords(command.replaceAll("\\\n", " ").replaceAll("\n", ";"))
  if (!words) return []
  const commands = []
  let segment = []
  for (const word of [...words, ";"]) {
    if (word && [...word].every((char) => ";&|()".includes(char))) {
      while (segment.length && /^[A-Za-z_][A-Za-z0-9_]*=/.test(segment[0])) segment.shift()
      if (segment.length && basename(segment[0]) === "bd") {
        const positional = []
        const flags = new Set()
        let skip = false
        for (const arg of segment.slice(1)) {
          if (skip) skip = false
          else if (arg.startsWith("-")) {
            flags.add(arg.split("=", 1)[0])
            skip = !arg.includes("=") && !BD_SWITCHES.has(arg)
          } else positional.push(arg)
        }
        if (positional.length) {
          const ids = positional.slice(1).filter((arg) => BEAD_ID.test(arg) && arg.length <= 128)
          commands.push({ name: positional[0], ids, flags })
        }
      }
      segment = []
    } else segment.push(word)
  }
  return commands
}

/** The Bead recorded after running *command* with *current* recorded. */
export function claimedBead(current, command) {
  let bead = current
  for (const { name, ids, flags } of bdCommands(command)) {
    if (name === "update" && flags.has("--claim") && ids.length === 1) bead = ids[0]
    else if ((name === "close" || name === "unclaim") && ids.includes(bead)) bead = ""
  }
  return bead
}

/** True unless an OpenCode tool.execute.after event shows a finished, successful command. */
export function failed(event) {
  if (event.status !== "completed") return true
  const metadata = event.result?.metadata ?? {}
  // A background command has not finished, so its outcome is unknown.
  if (metadata.status === "running" || metadata.timeout === true || metadata.signal !== undefined) return true
  return ["exit", "exitCode"].some((key) => Number.isInteger(metadata[key]) && metadata[key] !== 0)
}

/**
 * Per-OpenCode-session claimed Bead, shared by the server and TUI plugin processes.
 *
 * Only root sessions are reported, so a claim made in a subagent (child)
 * session is recorded against its root: a later claim anywhere in the family
 * replaces it, and a close or unclaim anywhere clears it. The server process
 * cannot look up a session's parent, so the TUI links each child to its root.
 */
export class BeadStore {
  constructor(directory = process.env.VAPULA_COORD_STATE_DIR ?? join(homedir(), ".local", "state", "vapula", "presence")) {
    this.directory = directory
  }

  path(openCodeSessionID, kind = "bead") {
    const digest = createHash("sha256").update(openCodeSessionID).digest("hex").slice(0, 24)
    return join(this.directory, `opencode-${digest}.${kind}`)
  }

  write(path, value) {
    mkdirSync(this.directory, { recursive: true, mode: 0o700 })
    const temporary = `${path}.${process.pid}.tmp`
    writeFileSync(temporary, JSON.stringify(value), { mode: 0o600 })
    renameSync(temporary, path)
  }

  /** The root session a child was linked to, or the session itself. */
  rootOf(openCodeSessionID) {
    try {
      const root = JSON.parse(readFileSync(this.path(openCodeSessionID, "root"), "utf8")).rootId
      if (typeof root === "string" && root) return root
    } catch { /* Not a linked child. */ }
    return openCodeSessionID
  }

  /**
   * Record that *child* belongs to *root*. A claim the child recorded under
   * its own ID before it was linked moves to the root.
   */
  link(child, root) {
    if (!child || !root || child === root) return
    if (this.rootOf(child) !== root) this.write(this.path(child, "root"), { rootId: root })
    const early = this.get(child)
    if (early) {
      this.set(root, early)
      this.set(child, "")
    }
  }

  get(openCodeSessionID) {
    try {
      const bead = JSON.parse(readFileSync(this.path(openCodeSessionID), "utf8")).beadId
      return typeof bead === "string" && BEAD_ID.test(bead) ? bead : ""
    } catch {
      return ""
    }
  }

  set(openCodeSessionID, bead) {
    const path = this.path(openCodeSessionID)
    if (!bead) {
      try { unlinkSync(path) } catch { /* Already clear. */ }
      return
    }
    this.write(path, { beadId: bead })
  }

  /** Apply one tool.execute.after event; returns the root session's Bead afterwards. */
  record(event) {
    const command = event?.input?.command
    const session = event?.sessionID ? this.rootOf(event.sessionID) : ""
    if (!SHELL_TOOLS.has(event?.tool) || typeof command !== "string" || !command.includes("bd")
        || !session || failed(event)) {
      return session ? this.get(session) : ""
    }
    const before = this.get(session)
    const bead = claimedBead(before, command)
    if (bead !== before) this.set(session, bead)
    return bead
  }
}
