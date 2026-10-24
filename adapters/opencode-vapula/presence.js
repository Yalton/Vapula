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

  async heartbeat(session, status, bead) {
    // The coordinator keeps a Bead until replaced, so an empty one clears it once.
    await this.request(`/sessions/${session.sessionId}/heartbeat`, "POST", session.sessionToken,
      { status, repository: this.repository ?? null, ...(bead || session.reportedBead ? { beadId: bead } : {}) })
    session.reportedBead = bead
  }

  async sync(openCodeSessionID, model, status, bead = "") {
    const identity = { provider: model?.providerID ?? "", id: model?.id ?? model?.modelID ?? "" }
    const modelKey = JSON.stringify(identity)
    const known = this.sessions.get(openCodeSessionID)
    if (known && known.modelKey === modelKey) {
      try {
        await this.heartbeat(known, status, bead)
        return known
      } catch (error) {
        if (error.status !== 401 && error.status !== 409) throw error
        this.sessions.delete(openCodeSessionID)
      }
    }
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
    const session = { ...registered, modelKey, reportedBead: "" }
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
