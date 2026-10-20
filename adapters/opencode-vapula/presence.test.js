import assert from "node:assert/strict"
import test from "node:test"
import { Presence } from "./presence.js"
import { repositoryFromRemote } from "./repository.js"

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
                                 repository: "yalt/watchtower", fetcher })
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

test("model switch replaces the session and publishes the new model", async () => {
  const registrations = []
  const fetcher = async (url, options) => {
    if (url.endsWith("/sessions") && options.method === "POST") {
      registrations.push(JSON.parse(options.body))
      const number = registrations.length
      return { ok: true, status: 201, json: async () => ({ sessionId: `cs-${number}`, sessionToken: `vcs-${number}` }) }
    }
    return { ok: true, status: 200, json: async () => ({}) }
  }
  const adapter = new Presence({ baseURL: "http://vapula", credential: "principal", fetcher })
  await adapter.sync("one", undefined, "idle")
  await adapter.sync("one", { providerID: "openai", id: "model-b" }, "idle")
  assert.equal(registrations.length, 2)
  assert.deepEqual(registrations[1].model, { provider: "openai", id: "model-b" })
  assert.equal(adapter.sessions.get("one").sessionId, "cs-2")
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
  assert.equal(repositoryFromRemote("git@gitea.example:yalt/watchtower.git", "gitea.example"), "yalt/watchtower")
  assert.equal(repositoryFromRemote("https://gitea.example/yalt/watchtower.git", "gitea.example"), "yalt/watchtower")
  assert.equal(repositoryFromRemote("https://github.com/yalt/watchtower.git", "gitea.example"), undefined)
  assert.equal(repositoryFromRemote("https://gitea.example/yalt/nested/name.git", "gitea.example"), undefined)
})
