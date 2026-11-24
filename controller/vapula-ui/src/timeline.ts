// The latest-snapshot-per-tool-call rule is adapted from timeline-items.ts in
// https://github.com/ColeMurray/background-agents at 1fdbd907c03fa6e9531f1896b8eb242ddef5fe25
// (MIT; see THIRD_PARTY_NOTICES.md).
import type { CachedEvent, Contact, EventRole, Piece, Review, Team } from "./api";

type Event = CachedEvent["event"];

/** Step markers carry no text the timeline shows; they only split activity into noise rows. */
const hidden = new Set(["step_start", "step_finish"]);

function snapshotKey(event: Event): string | null {
  if (event.type === "token") return `token:${String(event.messageId)}:${String(event.partId)}`;
  if (event.type === "tool_call" && event.callId) return `tool:${String(event.messageId)}:${String(event.callId)}`;
  return null;
}

/**
 * OpenCode re-sends a text or tool part every time it grows, each as its own event.
 * Keep only the latest snapshot of each part, at its own position and with its own ID,
 * so order follows the stored events. A tool result that omits the tool's name or
 * arguments (Claude Code's tool_result) keeps them from the earlier call snapshot.
 */
export function latestSnapshots<T extends { event: Event }>(items: T[]): T[] {
  const latest = new Map<string, number>();
  const firstTool = new Map<string, Event>();
  items.forEach(({ event }, index) => {
    const key = snapshotKey(event);
    if (!key) return;
    latest.set(key, index);
    if (event.type === "tool_call" && !firstTool.has(key) && event.tool) firstTool.set(key, event);
  });
  const result: T[] = [];
  items.forEach((item, index) => {
    const { event } = item;
    if (hidden.has(String(event.type ?? ""))) return;
    const key = snapshotKey(event);
    if (key && latest.get(key) !== index) return;
    const earlier = key ? firstTool.get(key) : undefined;
    const emptyArgs = !event.args || (typeof event.args === "object" && Object.keys(event.args).length === 0);
    result.push(earlier && (!event.tool || emptyArgs)
      ? { ...item, event: { ...event, tool: event.tool || earlier.tool, args: emptyArgs ? earlier.args : event.args } }
      : item);
  });
  return result;
}

/** The distinct tools in an activity group, in first-use order, for its collapsed summary. */
export function toolSummary(events: Event[]): string {
  const tools = [...new Set(events.filter((event) => event.type === "tool_call" && event.tool).map((event) => String(event.tool)))];
  return tools.join(", ");
}

/**
 * Split out a Task subagent's events (tagged with parentCallId, see
 * fleet/opencode_harness.py) so they render under their task's tool call.
 * Events whose task row is not shown stay in the main timeline.
 */
export function nestChildren<T extends { event: Event }>(items: T[]): { top: T[]; children: Map<string, T[]> } {
  const tasks = new Set(items.filter(({ event }) => event.type === "tool_call" && event.callId && !event.parentCallId)
    .map(({ event }) => String(event.callId)));
  const top: T[] = [];
  const children = new Map<string, T[]>();
  for (const item of items) {
    const parent = item.event.parentCallId;
    if (typeof parent === "string" && tasks.has(parent)) {
      const list = children.get(parent) ?? [];
      list.push(item);
      children.set(parent, list);
    } else top.push(item);
  }
  return { top, children };
}

/** The role a team job's event was written in and the agent that played it. */
export type Actor = { label: string; agent: string };

/** Who wrote an event: null outside team jobs (role "") and for roles this UI does not know.
 * A piece review event names the agent of the review attempt it came from (the one before its *seq*). */
export function eventActor(role: EventRole, pieceId: string, team: Team | undefined, pieces: Piece[] = [],
                           seq?: number): Actor | null {
  if (!role || !team) return null;
  const piece = pieces.find((p) => p.id === pieceId);
  const title = piece?.title ?? pieceId;
  if (role === "lead") return { label: "Lead", agent: team.lead };
  if (role === "builder") return { label: `Builder · ${title}`, agent: piece?.builder ?? "" };
  if (role === "piece-review") return { label: `Reviewer · ${title}`, agent: pieceReviewer(pieces.find((p) => p.id === pieceId), seq) };
  if (role === "final-review") return { label: "Final review", agent: team.final_reviewer };
  return null;
}

/** Who builds a piece now: the agent its latest attempt ran as; a pending piece waits for its assigned builder. */
export function pieceBuilder(piece: Piece): string {
  return (piece.state !== "pending" && piece.builder_agent) || piece.builder;
}

/** Pieces whose agents can still get a message (the server refuses merged and cancelled ones). */
export const pieceOpen = (p: Piece) => p.state !== "done" && p.state !== "merged" && p.state !== "cancelled";

/** The agent a piece's review attempt ran as: the latest one, or with *seq* the one that event came after
 * (an attempt's own events follow its event_seq). "" when none has started: the team's piece reviewer is
 * no guess, since a same-model swap reviews as another agent. */
export function pieceReviewer(piece: Piece | undefined, seq?: number): string {
  const attempts = piece?.review_attempts ?? [];
  const ran = seq === undefined ? attempts : attempts.filter((a) => a.event_seq < seq);
  return ran.at(-1)?.agent ?? "";
}

/** How a piece card or label names a review with no attempt yet. */
export const REVIEWER_NOT_STARTED = "reviewer (not started)";

/** A message between a team job's agents, or from the owner to one (Store._insert_agent_message); from and to are addresses. */
export const AGENT_MESSAGE = "fleet.agent-message";
const NOT_PIECES = new Set(["lead", "owner", "builders", "final-reviewer"]);

/** The piece an address names ("p3" and "reviewer:p3" both name p3); "" for the lead, the owner and the rest. */
export function addressPiece(address: string): string {
  if (address.startsWith("reviewer:")) return address.slice("reviewer:".length);
  return NOT_PIECES.has(address) ? "" : address;
}

/** How the timeline and the To picker name an address: "Clio · p2", "Rhea · p2 reviewer", "Lead", "You".
 * A *seq* names a reviewer as of that event; "p2 reviewer (not started)" before any review attempt. */
export function addressLabel(address: string, team: Team | undefined, pieces: Piece[],
                             name: (id: string) => string, seq?: number): string {
  if (address === "lead") return "Lead";
  if (address === "owner") return "You";
  if (address === "builders") return "All builders";
  if (address === "final-reviewer") return team ? `${name(team.final_reviewer)} · final reviewer` : "Final reviewer";
  const id = addressPiece(address);
  if (address.startsWith("reviewer:")) {
    const reviewer = team ? pieceReviewer(pieces.find((p) => p.id === id), seq) : "";
    return reviewer ? `${name(reviewer)} · ${id} reviewer` : `${id} ${team ? REVIEWER_NOT_STARTED : "reviewer"}`;
  }
  const piece = pieces.find((p) => p.id === id);
  return piece ? `${name(pieceBuilder(piece))} · ${id}` : id;
}

/** Whether a team message belongs under the piece filter: the sender's piece (the event's tag) or the recipient's. */
export function messageTouches(event: Event, pieceId: string, piece: string): boolean {
  return pieceId === piece || addressPiece(String(event.from ?? "")) === piece || addressPiece(String(event.to ?? "")) === piece;
}

/** The settings' agent for an id a team job recorded. An id the settings no longer have (a deleted agent,
 * or a tier such as "local" from before agents had their own ids) resolves only when exactly one live agent
 * is on that tier: with two or more it could name the wrong one, so the bare id shows instead. Never an
 * archived agent, never by provider. */
export function contactFor(contacts: Contact[], id: string): Contact | string {
  const own = contacts.find((c) => c.id === id);
  if (own || !id) return own ?? id;
  const onTier = contacts.filter((c) => c.tier === id && !c.archived);
  return onTier.length === 1 ? onTier[0] : id;
}
