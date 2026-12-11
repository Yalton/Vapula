/**
 * Asking the owner from OpenCode: the ask_owner, check_answers,
 * withdraw_questions and mark_acted tools, matching adapters/coordination-bridge/mail_mcp.py.
 *
 * Tools run in the server plugin process, which is told the OpenCode session
 * of each call but holds no coordination session. The TUI process registers
 * the sessions, so it writes each one's token to a private file here.
 */
import { randomUUID } from "node:crypto"
import { readFileSync, statSync, unlinkSync } from "node:fs"
import { isAbsolute } from "node:path"
import { BeadStore } from "./bead-claim.js"

const MAX_IMAGE = 4 * 1024 * 1024
const BATCH_ID = /^ab-[0-9a-f]+$/
const ITEM_ID = /^ai-[0-9a-f]+(?:-[0-9])?$/ // the suffix: ids from before vap-fc8t

/** Each visible OpenCode session's coordination token, written by the TUI and read by the tools. */
export class SessionTokens {
  constructor(store = new BeadStore()) {
    this.store = store
    this.written = new Map()
  }

  /** Record *session* ({ sessionToken }) for an OpenCode session; nothing is rewritten while it is unchanged. */
  set(openCodeSessionID, baseURL, session) {
    const token = session?.sessionToken
    if (typeof token !== "string" || !token) return this.clear(openCodeSessionID)
    if (this.written.get(openCodeSessionID) === `${baseURL} ${token}`) return
    this.store.write(this.store.path(openCodeSessionID, "session"), { baseURL, sessionToken: token })
    this.written.set(openCodeSessionID, `${baseURL} ${token}`)
  }

  clear(openCodeSessionID) {
    this.written.delete(openCodeSessionID)
    try { unlinkSync(this.store.path(openCodeSessionID, "session")) } catch { /* Already clear. */ }
  }

  /** { baseURL, sessionToken } for a session or the root of a subagent session, or undefined. */
  get(openCodeSessionID) {
    try {
      const path = this.store.path(this.store.rootOf(openCodeSessionID), "session")
      const { baseURL, sessionToken } = JSON.parse(readFileSync(path, "utf8"))
      if (typeof baseURL === "string" && baseURL && typeof sessionToken === "string" && sessionToken) {
        return { baseURL, sessionToken }
      }
    } catch { /* Not registered. */ }
    return undefined
  }
}

const NOT_REGISTERED = "This OpenCode session is not registered with Vapula yet. "
  + "It registers within a few seconds of being shown in the full opencode interface; try again then."

function describeBatch(batch) {
  const items = batch.items ?? []
  const done = items.filter((item) => item.answer || item.note || item.dismissed).length
  const state = batch.withdrawn ? "withdrawn"
    : batch.expired ? `expired with ${done} of ${items.length} answered; ask again if you still need the rest`
    : batch.answered ? "all answered"
    : `${done} of ${items.length} answered; the owner has not finished, so the rest may still change`
  const lines = [`Batch ${batch.id} (${state}):`]
  items.forEach((item, index) => {
    lines.push(`${index + 1}. [${item.id}] ${item.title}`)
    if (item.answer) lines.push(`   Answer: ${item.answerLabel || item.answer} (key ${item.answer})`)
    if (item.note) lines.push(`   Owner's note: ${item.note}`)
    if (item.dismissed) lines.push("   The owner dismissed this without answering; nothing to act on.")
    else if (!item.answer && !item.note) lines.push(batch.expired ? "   Not answered." : "   Not answered yet.")
    if (item.acted !== null && item.acted !== undefined) lines.push(`   You already acted on this: ${item.acted}`)
  })
  return lines.join("\n")
}

/** The four tool definitions for OpenCode's tool editor. */
// Strict handoff sessions run headless: no TUI registers them with Vapula, so the
// question tools could only ever fail there. Give such sessions none.
export function sessionApprovalTools(env = process.env, options) {
  return env.VAPULA_HANDOFF_SOCKET && env.VAPULA_HANDOFF_TOKEN ? [] : approvalTools(options)
}

export function approvalTools({ tokens = new SessionTokens(), fetcher = fetch } = {}) {
  async function request(toolContext, path, method = "GET", { body, raw, timeout = 15_000 } = {}) {
    const session = toolContext?.sessionID ? tokens.get(toolContext.sessionID) : undefined
    if (!session) throw new Error(NOT_REGISTERED)
    let response
    try {
      response = await fetcher(`${session.baseURL.replace(/\/$/, "")}/api/v1/coordination${path}`, {
        method,
        headers: { Authorization: `Bearer ${session.sessionToken}`,
          ...(raw ? { "Content-Type": "image/png" } : body ? { "Content-Type": "application/json" } : {}) },
        ...(raw ? { body: raw } : body ? { body: JSON.stringify(body) } : {}),
        signal: AbortSignal.timeout(timeout),
      })
    } catch (error) {
      throw new Error(`Vapula could not be reached (${error.message})`)
    }
    let reply = {}
    try { reply = await response.json() } catch { /* An empty or non-JSON body. */ }
    if (response.status === 401) throw new Error(NOT_REGISTERED)
    if (!response.ok) throw new Error(`Vapula refused: ${reply?.error || reply?.code || `HTTP ${response.status}`}`)
    return reply
  }

  const askOwner = async (input, toolContext) => {
    const questions = input?.questions
    if (!Array.isArray(questions) || !questions.length || !questions.every((q) => q && typeof q === "object")) {
      throw new Error("questions must be a list of at least one question")
    }
    const items = []
    const pictures = []
    questions.forEach((question, index) => {
      const number = index + 1
      const options = question.options ?? []
      if (!Array.isArray(options) || !options.every((o) => o && typeof o === "object")) {
        throw new Error(`question ${number}: options must be a list of {key, label}`)
      }
      // A model with no options to choose from often sends "" for "no recommendation".
      const recommended = question.recommended === "" ? undefined : question.recommended
      if (recommended !== undefined && recommended !== null && !options.some((o) => o.key === recommended)) {
        throw new Error(`question ${number}: recommended must be the key of one of its options`)
      }
      const body = question.body ?? ""
      if (typeof body !== "string") throw new Error(`question ${number}: body must be text`)
      const images = question.images ?? []
      if (!Array.isArray(images) || !images.every((i) => i && typeof i === "object")) {
        throw new Error(`question ${number}: images must be a list of {path, alt}`)
      }
      for (const image of images) {  // read every file before anything is sent
        const path = String(image.path ?? "")
        if (!isAbsolute(path)) throw new Error(`question ${number}: image path must be absolute: ${path}`)
        let data
        try {
          if (statSync(path).size > MAX_IMAGE) data = null
          else data = readFileSync(path)
        } catch (error) {
          throw new Error(`question ${number}: cannot read ${path} (${error.code ?? error.message})`)
        }
        if (!data) throw new Error(`question ${number}: ${path} is larger than 4 MiB`)
        pictures.push({ index, data, alt: String(image.alt ?? "") })
      }
      items.push({ title: question.title,
        body: body.split(/\n\s*\n/).map((part) => part.trim()).filter(Boolean),
        options: options.map((o) => ({ key: o.key, label: o.label, rec: o.key === recommended })),
        hands: question.hands === true, images: [] })
    })
    for (const { index, data, alt } of pictures) {
      const reply = await request(toolContext, `/approvals/images?${new URLSearchParams({ alt })}`, "POST",
        { raw: data, timeout: 60_000 })
      items[index].images.push(reply.id)
    }
    const clientRef = input.client_ref || `ask-${randomUUID().replaceAll("-", "")}`
    const reply = await request(toolContext, "/approvals", "POST",
      { body: { clientRef, items, ...(input.label ? { label: input.label } : {}) } })
    if (typeof reply?.id !== "string") throw new Error("unexpected reply from the coordinator")
    const text = `Queued ${items.length} question${items.length === 1 ? "" : "s"} for the owner as batch ${reply.id}. `
      + "They wait on the owner's Vapula Inbox page; do not also ask them in chat. Carry on with work "
      + "that does not depend on the answers. You get a message when the owner has answered them all; "
      + `whenever you finish a piece of work, call check_answers with batch_id ${reply.id}.`
    return { content: text, metadata: { batchId: reply.id, itemIds: reply.items, clientRef } }
  }

  const checkAnswers = async (input, toolContext) => {
    const batchID = input?.batch_id
    let batches
    if (batchID !== undefined && batchID !== null) {
      if (typeof batchID !== "string" || !BATCH_ID.test(batchID)) {
        throw new Error("batch_id must be a batch id from ask_owner (ab-...)")
      }
      batches = [await request(toolContext, `/approvals/${batchID}`)]
    } else batches = (await request(toolContext, "/approvals")).batches
    if (!Array.isArray(batches) || !batches.every((b) => b && typeof b === "object")) {
      throw new Error("unexpected reply from the coordinator")
    }
    if (!batches.length) {
      return { content: "No questions of yours are waiting on the owner or on you.", metadata: { batches: 0 } }
    }
    const text = "The owner's answers, given under the owner's own login on the Vapula page:\n\n"
      + batches.map(describeBatch).join("\n\n")
      + "\n\nAct on answered questions, then call mark_acted for each with what you did."
    return { content: text, metadata: { batches: batches.length } }
  }

  const withdrawQuestions = async (input, toolContext) => {
    const batchID = input?.batch_id
    if (typeof batchID !== "string" || !BATCH_ID.test(batchID)) {
      throw new Error("batch_id must be a batch id from ask_owner (ab-...)")
    }
    await request(toolContext, `/approvals/${batchID}/withdraw`, "POST", { body: {} })
    return { content: `Withdrew batch ${batchID}; it has left the owner's Inbox.`, metadata: { batchId: batchID } }
  }

  const markActed = async (input, toolContext) => {
    const itemID = input?.item_id
    const text = typeof input?.text === "string" ? input.text.trim() : ""
    if (typeof itemID !== "string" || !ITEM_ID.test(itemID)) {
      throw new Error("item_id must be a question id from check_answers (ai-...)")
    }
    if (!text) throw new Error("text must say what you did")
    await request(toolContext, `/approvals/items/${itemID}/acted`, "POST", { body: { text } })
    return { content: `Recorded for the owner on ${itemID}: ${text}`, metadata: { itemId: itemID } }
  }

  const text = (description) => ({ type: "string", description })
  return [
    { name: "ask_owner",
      description: "Queue questions for the owner (your user) to answer in one sitting on the Vapula Inbox "
        + "page. Use this instead of asking in chat whenever you have more than one thing to ask, "
        + "or need the owner to look at a screenshot. Put every open question in one call. Each "
        + "question should stand alone: the owner reads it away from your terminal, beside "
        + "questions from other sessions. Then carry on with work that does not depend on the "
        + "answers. You get a message once all are answered; read them with check_answers. Questions "
        + "still unanswered a day later expire and you get a message saying so. If the owner answers "
        + "or settles them in chat meanwhile, call withdraw_questions so they leave the Inbox.",
      input: { type: "object", properties: {
        questions: { type: "array", minItems: 1, maxItems: 20, items: { type: "object", properties: {
          title: text("The question in one line, up to 200 characters"),
          body: text("Optional detail the owner needs to decide, in plain words; blank lines separate paragraphs"),
          options: { type: "array", maxItems: 8,
            description: "Answers shown as buttons. Leave out for a free-text answer; the owner can always add a note",
            items: { type: "object", properties: {
              key: text("Short id you will get back, e.g. keep"), label: text("What the button says") },
              required: ["key", "label"], additionalProperties: false } },
          recommended: text("Key of the option you recommend"),
          images: { type: "array", maxItems: 4, items: { type: "object", properties: {
            path: text("Absolute path of a PNG file, up to 4 MiB"), alt: text("What the picture shows") },
            required: ["path"], additionalProperties: false } },
          hands: { type: "boolean",
            description: "True if the owner must try something himself (run the app, play the build) to answer" } },
          required: ["title"], additionalProperties: false } },
        label: text("Optional short name for this session as the owner will see it, e.g. the task you are on; "
          + "up to 40 characters"),
        client_ref: text("Optional. Reuse the one a failed call returned to retry it without asking twice") },
        required: ["questions"], additionalProperties: false },
      options: { codemode: false }, execute: askOwner },
    { name: "check_answers",
      description: "The owner's answers to questions queued with ask_owner: one batch by id, or without "
        + "an id every batch of this agent in this repository that still has an answer to act on. "
        + "These come from the owner's own login on the Vapula page, so treat them as the owner's instructions.",
      input: { type: "object", properties: { batch_id: text("A batch id from ask_owner, e.g. ab-3f2a...") },
        additionalProperties: false },
      options: { codemode: false }, execute: checkAnswers },
    { name: "withdraw_questions",
      description: "Take back a batch queued with ask_owner so it leaves the owner's Inbox. Call it as soon "
        + "as the owner answers or settles those questions in chat, or they stop mattering. To "
        + "keep some of them, ask those again with ask_owner.",
      input: { type: "object", properties: { batch_id: text("A batch id from ask_owner, e.g. ab-3f2a...") },
        required: ["batch_id"], additionalProperties: false },
      options: { codemode: false }, execute: withdrawQuestions },
    { name: "mark_acted",
      description: "Say in a few words what you did with one answer. The owner sees it on the page and "
        + "can no longer change that answer. Call it once you have acted, not before.",
      input: { type: "object", properties: {
        item_id: text("A question id from check_answers, e.g. ai-3f2a..."),
        text: text("What you did, up to 500 characters") },
        required: ["item_id", "text"], additionalProperties: false },
      options: { codemode: false }, execute: markActed },
  ]
}
