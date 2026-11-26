import { useEffect, useState } from "react";
import { ArrowLeft } from "lucide-react";
import { api, ApprovalItem, Approvals as ApprovalsData, isAnswered, isAuthLost } from "./api";

type Group = { batch: string; label: string; items: ApprovalItem[] };
type Change = { answer?: string; note?: string; dismissed?: boolean };

/** Questions agent sessions on the owner's machine queued for him (vap-zm2c), answered here in one
 * sitting: each option is a button that saves at once, and every question takes a note. A question
 * already settled elsewhere, such as in the agent's chat, can be dismissed instead (vap-lb7i). A
 * question answered during this visit keeps its card, so a note can follow the click; the rest fold
 * away. */
export function Approvals({ data, repo, onBack, onChanged, onAuthLost }:
  { data: ApprovalsData; repo: string; onBack: () => void; onChanged: () => void; onAuthLost: () => void }) {
  // Cards kept open although their batch is done: answered in this visit, or reopened with Change.
  const [pinned, setPinned] = useState<string[]>([]);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [zoom, setZoom] = useState<{ src: string; alt: string } | null>(null);

  const open = data.open.filter((batch) => batch.repo === repo);
  const answered = data.answered.filter((item) => item.repo === repo);
  const groups: Group[] = open.map((b) => ({ batch: b.id, label: b.session_label, items: [...b.items] }));
  for (const item of answered) {
    if (!pinned.includes(item.id)) continue;
    const group = groups.find((g) => g.batch === item.batch_id);
    if (group) group.items.push(item);
    else groups.push({ batch: item.batch_id, label: item.session_label, items: [item] });
  }
  const folded = answered.filter((item) => !pinned.includes(item.id));
  const openCount = open.reduce((n, b) => n + b.items.filter((i) => !isAnswered(i)).length, 0);

  const save = (item: ApprovalItem, change: Change) => {
    setBusy(item.id); setError("");
    setPinned((ids) => ids.includes(item.id) ? ids : [...ids, item.id]);
    return api.answerApproval(item.id, change).then(onChanged)
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setError(`Could not save: ${err instanceof Error ? err.message : "the request failed"}`); onChanged(); })
      .finally(() => setBusy(""));
  };

  return <main aria-label="Approvals" className="h-full min-h-0 min-w-0 overflow-y-auto bg-(--surface-main) px-4 py-6 sm:px-8">
    <div className="mx-auto flex max-w-2xl flex-col gap-5">
      <header>
        <div className="flex items-center gap-2">
          <button type="button" onClick={onBack} aria-label="Back to Inbox"
            className="hidden shrink-0 rounded-lg p-2 text-slate-400 hover:bg-white/5 max-sm:block"><ArrowLeft size={19} /></button>
          <h1 className="min-w-0 break-words text-xl font-semibold tracking-tight text-white">{repo || "No project"}</h1>
        </div>
        <p className="mt-1 text-sm text-slate-400" data-testid="approvals-summary">{openCount === 0
          ? "Every question is answered. The agents are told about a minute after your last change."
          : `${openCount} ${openCount === 1 ? "question needs" : "questions need"} an answer. Pick one and it is saved straight away. `
            + "Questions left unanswered for a day expire, and the agent is told."}</p>
        {error && <p role="alert" className="mt-2 rounded-lg bg-red-400/10 px-3 py-2 text-sm text-red-200">{error}</p>}
      </header>
      <div className="flex flex-col gap-3">
        {groups.map((group) => {
          const left = group.items.filter((i) => !isAnswered(i)).length;
          return <div key={group.batch} data-testid="approval-batch" className="flex flex-col gap-3">
            <p className="text-xs text-slate-400"><span className="font-medium text-slate-200">{group.label}</span>
              {" · "}{left === 0 ? "all answered" : `${left} of ${group.items.length} left`}</p>
            {group.items.map((item) => <Card key={item.id} item={item} busy={busy === item.id} save={save} onZoom={setZoom} />)}
          </div>;
        })}
      </div>
      {folded.length > 0 && <details data-testid="approvals-answered" className="rounded-2xl border border-white/8 bg-white/3 px-4 py-3">
        <summary className="cursor-pointer text-sm font-semibold text-slate-200">Answered ({folded.length})</summary>
        <ul className="mt-2 divide-y divide-white/8">{folded.map((item) => {
          const picked = item.options.find((o) => o.key === item.answer);
          return <li key={item.id} className="flex items-baseline gap-3 py-2 text-sm">
            <span className="min-w-0 flex-1"><span className="font-medium text-slate-100">{item.title}</span>
              <span className="text-slate-400">{" — "}{item.dismissed ? "dismissed"
                : [picked?.label, item.note].filter(Boolean).join(" — ")}</span>
              {item.acted !== null && <span className="block text-xs text-slate-500">{item.session_label} did: {item.acted}</span>}</span>
            {item.acted === null && <button type="button" aria-label={`Change answer: ${item.title}`}
              onClick={() => setPinned((ids) => [...ids, item.id])}
              className="shrink-0 text-xs font-medium text-violet-200 hover:underline">Change</button>}
          </li>;
        })}</ul>
      </details>}
    </div>
    {zoom && <div role="dialog" aria-label={zoom.alt || "Screenshot"} onClick={() => setZoom(null)}
      className="fixed inset-0 z-50 flex cursor-zoom-out items-center justify-center bg-black/80 p-4">
      <img src={zoom.src} alt={zoom.alt} className="max-h-full max-w-full rounded-lg" />
    </div>}
  </main>;
}

const URL_RE = /(https?:\/\/[^\s<>]+)/g;
const TRAILING_PUNCT_RE = /[.,;:!?)]+$/;

function linkify(text: string) {
  const parts = text.split(URL_RE);
  if (parts.length === 1) return text;
  return parts.map((part, index) => {
    if (index % 2 === 0) return part;
    const match = part.match(TRAILING_PUNCT_RE);
    const trail = match ? match[0] : "";
    const href = trail ? part.slice(0, -trail.length) : part;
    if (!href) return part;
    return <span key={index}>
      <a href={href} target="_blank" rel="noopener noreferrer"
        className="break-all text-violet-300 underline decoration-violet-300/60 underline-offset-2 hover:text-violet-200">{href}</a>
      {trail}
    </span>;
  });
}

function Card({ item, busy, save, onZoom }: { item: ApprovalItem; busy: boolean;
  save: (item: ApprovalItem, change: Change) => Promise<void>;
  onZoom: (image: { src: string; alt: string }) => void }) {
  // The note is the owner's until saved: a poll that brings the stored note must not wipe typing.
  const [note, setNote] = useState(item.note);
  const [dirty, setDirty] = useState(false);
  useEffect(() => { if (!dirty) setNote(item.note); }, [item.note, dirty]);
  const locked = item.acted !== null;
  return <article data-testid="approval-card" aria-label={item.title}
    className="flex flex-col gap-3 rounded-2xl border border-white/10 bg-(--surface-panel) p-4 sm:p-5">
    {item.hands && <p className="text-xs font-semibold text-amber-200">Needs you hands-on</p>}
    <h3 className="text-base font-semibold text-white">{item.title}</h3>
    {item.body.map((paragraph, n) => <p key={n} className="whitespace-pre-wrap text-sm leading-6 text-slate-300">{linkify(paragraph)}</p>)}
    {item.images.map((image) => {
      const src = `/api/approvals/images/${image.id}`;
      return <button key={image.id} type="button" onClick={() => onZoom({ src, alt: image.alt })}
        aria-label={`Enlarge: ${image.alt || "screenshot"}`} className="block cursor-zoom-in overflow-hidden rounded-lg border border-white/10">
        <img src={src} alt={image.alt} loading="lazy" className="block max-w-full" />
      </button>;
    })}
    {item.options.length > 0 && <div className="flex flex-col gap-2">{item.options.map((option) => {
      const picked = item.answer === option.key;
      return <button key={option.key} type="button" aria-pressed={picked} disabled={locked || busy}
        onClick={() => save(item, { answer: option.key })}
        className={`flex items-baseline gap-2.5 rounded-xl border px-3.5 py-2.5 text-left text-sm font-medium transition disabled:cursor-default disabled:opacity-60 ${picked
          ? "border-violet-300/50 bg-violet-300/15 text-white" : "border-white/12 text-slate-100 hover:border-violet-300/50 hover:bg-white/5"}`}>
        <span aria-hidden="true" className="w-4 shrink-0 text-violet-200">{picked ? "✓" : ""}</span>
        <span className="min-w-0 flex-1">{option.label}</span>
        {option.rec && <span className="shrink-0 text-xs font-semibold text-violet-200">Recommended</span>}
      </button>;
    })}</div>}
    <textarea aria-label={`Note: ${item.title}`} value={note} maxLength={4000} rows={2} disabled={locked}
      onChange={(e) => { setNote(e.target.value); setDirty(true); }}
      placeholder={item.options.length ? "Optional note for the agent" : "Your answer"}
      className="w-full resize-y rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-white outline-none placeholder:text-slate-400 focus:border-violet-300/50 disabled:opacity-60" />
    <div className="flex flex-wrap items-center gap-2">
      <button type="button" disabled={locked || busy || !dirty} onClick={() => save(item, { note }).then(() => setDirty(false))}
        className="rounded-lg bg-violet-400 px-3 py-1.5 text-sm font-medium text-slate-950 hover:bg-violet-300 disabled:cursor-not-allowed disabled:opacity-40">Save note</button>
      {item.answer && <button type="button" disabled={locked || busy} onClick={() => save(item, { answer: "" })}
        className="rounded-lg border border-white/12 px-3 py-1.5 text-sm text-slate-200 hover:bg-white/5 disabled:opacity-40">Clear my answer</button>}
      {!isAnswered(item) && <button type="button" disabled={locked || busy}
        title="Already settled, for example in the agent's chat: take it off this page and tell the agent"
        onClick={() => save(item, { dismissed: true })}
        className="rounded-lg border border-white/12 px-3 py-1.5 text-sm text-slate-200 hover:bg-white/5 disabled:opacity-40">Dismiss</button>}
      {item.dismissed && <button type="button" disabled={locked || busy} onClick={() => save(item, { dismissed: false })}
        className="rounded-lg border border-white/12 px-3 py-1.5 text-sm text-slate-200 hover:bg-white/5 disabled:opacity-40">Undo dismiss</button>}
      {isAnswered(item) && !locked && !dirty && <span role="status" className="text-xs text-slate-400">
        {item.dismissed ? "Dismissed. The agent will be told it needs no answer." : "Saved"}</span>}
    </div>
    {locked && <p className="text-xs text-slate-400">The agent has acted on this: {item.acted}</p>}
  </article>;
}
