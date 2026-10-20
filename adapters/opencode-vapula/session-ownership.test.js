import assert from "node:assert/strict"
import test from "node:test"
import { SessionOwnership } from "./session-ownership.js"

test("shared tabs only register sessions visited by this TUI", () => {
  const alpha = new SessionOwnership()
  const beta = new SessionOwnership()
  const tabs = [{ sessionID: "alpha" }, { sessionID: "beta" }]
  assert.deepEqual([...alpha.visible(undefined, tabs)], [])
  assert.deepEqual([...beta.visible(undefined, tabs)], [])
  assert.deepEqual([...alpha.visible("alpha", tabs)], ["alpha"])
  assert.deepEqual([...beta.visible("beta", tabs)], ["beta"])
  assert.deepEqual([...alpha.visible(undefined, tabs)], ["alpha"])
  assert.deepEqual([...beta.visible(undefined, tabs)], ["beta"])
})

test("a TUI keeps visited tabs and drops them when closed", () => {
  const owned = new SessionOwnership()
  owned.visible("first", [{ sessionID: "first" }])
  assert.deepEqual([...owned.visible("second", [
    { sessionID: "first" }, { sessionID: "second" }])], ["first", "second"])
  assert.deepEqual([...owned.visible(undefined, [{ sessionID: "second" }])], ["second"])
  assert.deepEqual([...owned.visible(undefined, [
    { sessionID: "first" }, { sessionID: "second" }])], ["second"])
  assert.deepEqual([...owned.visible(undefined, [])], [])
})
