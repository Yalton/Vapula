/** The coordinator's rule for model fields: short printable strings. */
const validModelField = (value) => typeof value === "string" && value.length <= 128 && /^(?:[^\p{C}\p{Z}]| )*$/u.test(value)

/** {provider, id} for an OpenCode model, or undefined when absent or one the server would reject. */
function modelIdentity(model) {
  if (!model) return undefined
  const identity = { provider: model.providerID ?? "", id: model.id ?? model.modelID ?? "" }
  return validModelField(identity.provider) && validModelField(identity.id) ? identity : undefined
}

/** Presence transport independent of OpenCode's UI API. */
export class Presence {
  constructor({ baseURL, credential, repository, beadsDatabase, version, fetcher = fetch }) {
    this.baseURL = baseURL.replace(/\/$/, "")
    this.credential = credential
    this.repository = repository || undefined
    this.beadsDatabase = beadsDatabase || undefined
    this.version = version || undefined
    this.fetcher = fetcher
    this.sessions = new Map()
  }

  async request(path, method, token, body) {
    const response = await this.fetcher(`${this.baseURL}/api/v1/coordination${path}`, {
      method,
      headers: { Authorization: `Bearer ${token}`, ...(body ? { "Content-Type": "application/json" } : {}) },
      ...(body ? { body: JSON.stringify(body) } : {}),
      signal: AbortSignal.timeout(5000),
    })
    if (!response.ok) {
      const error = new Error(`Vapula coordination HTTP ${response.status}`)
      error.status = response.status
      throw error
    }
    return response.status === 204 ? {} : response.json()
  }

  async heartbeat(session, status, bead, model) {
    // The coordinator keeps a Bead until replaced, so an empty one clears it once.
    await this.request(`/sessions/${session.sessionId}/heartbeat`, "POST", session.sessionToken,
      { status, repository: this.repository ?? null, ...(bead || session.reportedBead ? { beadId: bead } : {}),
        ...(model ? { model } : {}) })
    session.reportedBead = bead
    if (model) session.identity = model
  }

  async sync(openCodeSessionID, model, status, bead = "") {
    // Unknown or invalid models are never sent (the server answers 400); the last good one stands.
    const reported = modelIdentity(model)
    const known = this.sessions.get(openCodeSessionID)
    if (known) {
      const changed = reported && (reported.provider !== known.identity.provider || reported.id !== known.identity.id)
      try {
        await this.heartbeat(known, status, bead, changed ? reported : undefined)
        return known
      } catch (error) {
        if (error.status !== 401 && error.status !== 409) throw error
        this.sessions.delete(openCodeSessionID)
      }
    }
    const identity = reported ?? known?.identity ?? { provider: "", id: "" }
    const registered = await this.request("/sessions", "POST", this.credential, {
      schemaVersion: 1,
      instanceId: `opencode:${process.pid}:${openCodeSessionID}`,
      runtime: "opencode",
      repository: this.repository,
      model: identity,
      capabilities: { runtimeVersion: this.version, supportsSafePause: false, supportsPromptInjection: false, supportsWorkspaceSwitch: false },
      ...(this.beadsDatabase ? { beadsDatabase: this.beadsDatabase } : {}),
    })
    // A new session starts with no Bead; report a claimed one at once.
    const session = { ...registered, identity, reportedBead: "" }
    this.sessions.set(openCodeSessionID, session)
    if (bead) await this.heartbeat(session, status, bead)
    return session
  }

  nextHeartbeatDelay() {
    const intervals = [...this.sessions.values()].map((session) => session.heartbeatIntervalSeconds)
      .filter((seconds) => Number.isFinite(seconds) && seconds > 0)
    return intervals.length ? Math.max(500, Math.floor(Math.min(...intervals) * 500)) : 5000
  }

  async remove(openCodeSessionID) {
    const known = this.sessions.get(openCodeSessionID)
    if (!known) return
    this.sessions.delete(openCodeSessionID)
    try {
      await this.request(`/sessions/${known.sessionId}`, "DELETE", known.sessionToken)
    } catch {
      // Lease expiry removes a session if the adapter has already lost the network.
    }
  }

  async close() {
    await Promise.all([...this.sessions.keys()].map((id) => this.remove(id)))
  }
}
