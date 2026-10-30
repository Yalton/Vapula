import assert from "node:assert/strict"
import { execFileSync } from "node:child_process"
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import test from "node:test"
import { Presence } from "./presence.js"
import { DEFAULT_URL, beadsDatabase, clientSetting, repositoryFromRemote } from "./repository.js"

function recorder() {
  const calls = []
  let next = 0
  const fetcher = async (url, options) => {
    calls.push({ url, method: options.method, token: options.headers.Authorization, body: options.body && JSON.parse(options.body) })
    if (url.endsWith("/sessions") && options.method === "POST") {
      const id = ++next
      return { ok: true, status: 201, json: async () => ({ sessionId: `cs-${id}`, sessionToken: `vcs-${id}` }) }
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) }
  }
  return { calls, fetcher }
}

function checkout(t, metadata) {
  const root = mkdtempSync(join(tmpdir(), "vapula-beads-db-"))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const main = join(root, "main")
  const git = (...args) => execFileSync("git", args, { cwd: main, stdio: "ignore" })
  mkdirSync(main)
  git("init", "-q", "-b", "master")
  git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "init")
  if (metadata !== undefined) {
    mkdirSync(join(main, ".beads"))
    writeFileSync(join(main, ".beads", "metadata.json"), JSON.stringify(metadata))
  }
  git("worktree", "add", "-q", join(root, "linked"), "-b", "linked")
  return { main, linked: join(root, "linked"), root }
}

test("two OpenCode sessions register separately, heartbeat and disconnect", async () => {
  const calls = []
  let next = 0
  const fetcher = async (url, options) => {
    calls.push({ url, method: options.method, token: options.headers.Authorization, body: options.body && JSON.parse(options.body) })
    if (url.endsWith("/sessions") && options.method === "POST") {
      const id = ++next
      return { ok: true, status: 201, json: async () => ({ sessionId: `cs-${id}`, sessionToken: `vcs-${id}`, heartbeatIntervalSeconds: 2 }) }
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) }
  }
  const adapter = new Presence({ baseURL: "http://vapula/", credential: "principal-token", version: "2.0.32",
                                 repository: "example-owner/watchtower", fetcher })
  await adapter.sync("one", { providerID: "gemini", id: "model-a" }, "idle")
  await adapter.sync("two", { providerID: "openai", id: "model-b" }, "working")
  assert.equal(adapter.sessions.size, 2)
  assert.equal(adapter.nextHeartbeatDelay(), 1000)
  assert.equal(calls[0].body.instanceId.endsWith(":one"), true)
  assert.equal(calls[0].body.capabilities.runtimeVersion, "2.0.32")
  assert.deepEqual(calls[1].body.model, { provider: "openai", id: "model-b" })
  await adapter.sync("one", { providerID: "gemini", id: "model-a" }, "working")
  assert.equal(calls[2].token, "Bearer vcs-1")
  await adapter.remove("two")
  assert.equal(adapter.sessions.size, 1)
  assert.equal(calls.at(-1).method, "DELETE")
  await adapter.close()
  assert.equal(adapter.sessions.size, 0)
})

test("a changed model is sent once on the next heartbeat, not by re-registering", async () => {
  const { calls, fetcher } = recorder()
  const adapter = new Presence({ baseURL: "http://vapula", credential: "principal", fetcher })
  await adapter.sync("one", { providerID: "openai", id: "a" }, "idle")
  await adapter.sync("one", { providerID: "openai", id: "b" }, "idle")
  await adapter.sync("one", { providerID: "openai", id: "b" }, "idle")
  assert.equal(calls.filter((c) => c.url.endsWith("/sessions")).length, 1)
  assert.deepEqual(calls[1].body.model, { provider: "openai", id: "b" })
  assert.equal("model" in calls[2].body, false)
})

test("an unchanged or unknown model is not sent on heartbeat", async () => {
  const { calls, fetcher } = recorder()
  const adapter = new Presence({ baseURL: "http://vapula", credential: "principal", fetcher })
  await adapter.sync("one", { providerID: "openai", id: "a" }, "idle")
  await adapter.sync("one", { providerID: "openai", id: "a" }, "working")
  await adapter.sync("one", undefined, "working")
  assert.equal(calls.slice(1).some((c) => "model" in c.body), false)
})

test("an invalid model is never sent", async () => {
  const { calls, fetcher } = recorder()
  const adapter = new Presence({ baseURL: "http://vapula", credential: "principal", fetcher })
  await adapter.sync("one", { providerID: "openai", id: "a" }, "idle")
  for (const bad of [{ providerID: "x".repeat(129), id: "a" }, { providerID: "openai", id: "a\nb" }, { providerID: 5, id: "a" }]) {
    await adapter.sync("one", bad, "idle")
  }
  assert.equal(calls.slice(1).some((c) => "model" in c.body), false)
  await new Presence({ baseURL: "http://vapula", credential: "p", fetcher }).sync("two", { providerID: "o", id: "a\u0000" }, "idle")
  assert.deepEqual(calls.at(-1).body.model, { provider: "", id: "" })
})

test("re-registration after an expired token uses the latest model", async () => {
  const { calls, fetcher } = recorder()
  let expire = false
  const wrapped = async (url, options) => (expire && url.includes("/heartbeat") ? { ok: false, status: 401 } : fetcher(url, options))
  const adapter = new Presence({ baseURL: "http://vapula", credential: "principal", fetcher: wrapped })
  await adapter.sync("one", { providerID: "openai", id: "a" }, "idle")
  await adapter.sync("one", { providerID: "openai", id: "b" }, "idle")
  expire = true
  await adapter.sync("one", undefined, "idle")
  assert.deepEqual(calls.at(-1).body.model, { provider: "openai", id: "b" })
})

test("an expired session token triggers fresh registration", async () => {
  let registered = 0
  const fetcher = async (url, options) => {
    if (url.endsWith("/sessions")) {
      registered += 1
      return { ok: true, status: 201, json: async () => ({ sessionId: `cs-${registered}`, sessionToken: `vcs-${registered}` }) }
    }
    return { ok: false, status: 401 }
  }
  const adapter = new Presence({ baseURL: "http://vapula", credential: "principal", fetcher })
  await adapter.sync("one", undefined, "idle")
  await adapter.sync("one", undefined, "working")
  assert.equal(registered, 2)
  assert.equal(adapter.sessions.get("one").sessionId, "cs-2")
})

test("remote discovery accepts only the configured Gitea host and owner/name", () => {
  assert.equal(repositoryFromRemote("git@gitea.example.net:example-owner/watchtower.git", "gitea.example.net"), "example-owner/watchtower")
  assert.equal(repositoryFromRemote("https://gitea.example.net/example-owner/watchtower.git", "gitea.example.net"), "example-owner/watchtower")
  assert.equal(repositoryFromRemote("https://github.com/example-owner/watchtower.git", "gitea.example.net"), undefined)
  assert.equal(repositoryFromRemote("https://gitea.example.net/example-owner/nested/name.git", "gitea.example.net"), undefined)
})

test("registration carries the beadsDatabase only when one is known", async () => {
  const { calls, fetcher } = recorder()
  await new Presence({ baseURL: "http://vapula", credential: "p", repository: "example-owner/vapula",
                       beadsDatabase: "vapula", fetcher }).sync("one", undefined, "idle")
  await new Presence({ baseURL: "http://vapula", credential: "p", repository: "example-owner/vapula", fetcher })
    .sync("two", undefined, "idle")
  assert.equal(calls[0].body.beadsDatabase, "vapula")
  assert.equal("beadsDatabase" in calls[1].body, false)
})

test("beadsDatabase reads server-mode metadata, also from a linked worktree", (t) => {
  const { main, linked } = checkout(t, { backend: "dolt", dolt_mode: "server", dolt_database: "vapula" })
  assert.equal(beadsDatabase(main), "vapula")
  assert.equal(beadsDatabase(linked), "vapula")
  assert.equal(beadsDatabase(join(main, ".beads")), "vapula")
  for (const name of ["AlephNought", "Ancilla_Suite", "my_repo-2"]) {
    assert.equal(beadsDatabase(checkout(t, { dolt_mode: "server", dolt_database: name }).main), name)
  }
})

test("beadsDatabase is absent outside server mode, without metadata, or when invalid", (t) => {
  assert.equal(beadsDatabase(checkout(t, { backend: "dolt", dolt_mode: "embedded", dolt_database: "vapula" }).main), undefined)
  assert.equal(beadsDatabase(checkout(t, undefined).linked), undefined)
  assert.equal(beadsDatabase(checkout(t, { dolt_mode: "server", dolt_database: "Bad Name" }).main), undefined)
  assert.equal(beadsDatabase(checkout(t, { dolt_mode: "server", dolt_database: "Ancilla-Suite" }).main), undefined)
  assert.equal(beadsDatabase(checkout(t, { dolt_mode: "server", dolt_database: "x".repeat(65) }).main), undefined)
  assert.equal(beadsDatabase(checkout(t, ["server"]).main), undefined)
  const outside = mkdtempSync(join(tmpdir(), "vapula-no-git-"))
  t.after(() => rmSync(outside, { recursive: true, force: true }))
  assert.equal(beadsDatabase(outside), undefined)
  assert.equal(beadsDatabase(undefined), undefined)
})

test("a worktree's own metadata wins over the main checkout's", (t) => {
  const { linked } = checkout(t, { dolt_mode: "server", dolt_database: "main_db" })
  mkdirSync(join(linked, ".beads"))
  writeFileSync(join(linked, ".beads", "metadata.json"), JSON.stringify({ dolt_mode: "server", dolt_database: "linked_db" }))
  assert.equal(beadsDatabase(linked), "linked_db")
})

test("heartbeats carry the claimed Bead and send an empty one once when it clears", async () => {
  const { calls, fetcher } = recorder()
  const adapter = new Presence({ baseURL: "http://vapula", credential: "p", repository: "example-owner/vapula", fetcher })
  await adapter.sync("one", undefined, "idle")
  await adapter.sync("one", undefined, "working")
  assert.equal("beadId" in calls[1].body, false)
  await adapter.sync("one", undefined, "working", "vap-g7ff")
  assert.equal(calls[2].body.beadId, "vap-g7ff")
  await adapter.sync("one", undefined, "idle", "")
  assert.equal(calls[3].body.beadId, "")
  await adapter.sync("one", undefined, "idle", "")
  assert.equal("beadId" in calls[4].body, false)
})

test("a fresh registration reports an already claimed Bead at once", async () => {
  const { calls, fetcher } = recorder()
  const adapter = new Presence({ baseURL: "http://vapula", credential: "p", repository: "example-owner/vapula", fetcher })
  await adapter.sync("one", undefined, "working", "vap-g7ff")
  assert.equal(calls[0].url.endsWith("/sessions"), true)
  assert.deepEqual(calls[1].body, { status: "working", repository: "example-owner/vapula", beadId: "vap-g7ff" })
  assert.equal(calls[1].token, "Bearer vcs-1")
})

test("parallel sessions report their own Beads", async () => {
  const { calls, fetcher } = recorder()
  const adapter = new Presence({ baseURL: "http://vapula", credential: "p", repository: "example-owner/vapula", fetcher })
  await adapter.sync("one", undefined, "idle")
  await adapter.sync("two", undefined, "idle")
  await adapter.sync("one", undefined, "working", "vap-a")
  await adapter.sync("two", undefined, "working", "vap-b")
  await adapter.sync("one", undefined, "idle", "")
  await adapter.sync("two", undefined, "working", "vap-b")
  const beats = calls.filter((call) => call.url.endsWith("/heartbeat"))
    .map((call) => [call.token, call.body.beadId])
  assert.deepEqual(beats, [["Bearer vcs-1", "vap-a"], ["Bearer vcs-2", "vap-b"], ["Bearer vcs-1", ""], ["Bearer vcs-2", "vap-b"]])
})

test("client settings come from the environment, then client.env, then the fallback", () => {
  const dir = mkdtempSync(join(tmpdir(), "vapula-client-"))
  try {
    const config = join(dir, "client.env")
    const env = { VAPULA_CLIENT_CONFIG: config }
    assert.equal(clientSetting("VAPULA_URL", DEFAULT_URL, env), "http://127.0.0.1:8800")
    assert.equal(clientSetting("VAPULA_GITEA_HOST", "", env), "")
    writeFileSync(config, "# comment\n\nVAPULA_URL=http://old:1\n  VAPULA_URL =  http://file:8800  \nnoise\n")
    assert.equal(clientSetting("VAPULA_URL", DEFAULT_URL, env), "http://file:8800")
    assert.equal(clientSetting("VAPULA_URL", DEFAULT_URL, { ...env, VAPULA_URL: "http://env:1" }), "http://env:1")
    assert.equal(clientSetting("VAPULA_URL", DEFAULT_URL, { ...env, VAPULA_URL: "" }), "http://file:8800")
    writeFileSync(config, "VAPULA_URL=http://file:8800\nVAPULA_URL=\n")
    assert.equal(clientSetting("VAPULA_URL", DEFAULT_URL, env), DEFAULT_URL)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test("with no Gitea host no remote maps to a repository", () => {
  assert.equal(repositoryFromRemote("git@gitea.example.net:example-owner/watchtower.git", ""), undefined)
  assert.equal(repositoryFromRemote("git@gitea.example.net:example-owner/watchtower.git", undefined), undefined)
})
