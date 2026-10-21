/** A shared OpenCode tab list is not evidence that this TUI owns a session. */
export class SessionOwnership {
  constructor() {
    this.visited = new Set()
  }

  visible(routeRootID, tabs) {
    const open = new Set(tabs.map((tab) => tab.sessionID))
    if (routeRootID) {
      this.visited.add(routeRootID)
      open.add(routeRootID)
    }
    for (const id of this.visited) {
      if (!open.has(id)) this.visited.delete(id)
    }
    return new Set(this.visited)
  }
}
