import { FormEvent, useState } from "react";
import { ArrowRight } from "lucide-react";
import { api, Contact, GoalInput, PastGate, Thread } from "./api";

const FIELD = "h-11 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 text-sm text-white outline-none placeholder:text-slate-500 focus:border-violet-300/60";
const LABEL = "mb-2 block text-sm font-medium text-slate-200";

type GoalForm = { on: boolean; mode: "check" | "metric"; command: string; target: string; direction: "min" | "max";
  keep: "all" | "best"; iterations: string; minutes: string; tokens: string };
const NO_GOAL: GoalForm = { on: false, mode: "check", command: "", target: "", direction: "min", keep: "all", iterations: "5", minutes: "480", tokens: "" };

/** The goal the form describes; the server checks the ranges (vapula.goals.parse) and names a bad field. */
function goalInput(form: GoalForm): GoalInput | undefined {
  if (!form.on) return undefined;
  const caps = { max_iterations: Number(form.iterations), max_minutes: Number(form.minutes), 
    // Blank means no token limit: the iteration and minute caps bound the loop.
    ...(form.tokens.trim() === "" ? {} : { token_budget: Number(form.tokens) }) };
  return form.mode === "check" ? { stop_command: form.command, ...caps }
    // A blank target stays unset, so the server names the missing field instead of reading 0.
    : { metric_command: form.command, target: form.target.trim() === "" ? undefined : Number(form.target),
      direction: form.direction, keep: form.keep, ...caps };
}

/** Goal job fields: keep running iterations on one branch until a check passes or a cap is reached. */
function GoalFields({ form, onChange }: { form: GoalForm; onChange: (form: GoalForm) => void }) {
  const set = (patch: Partial<GoalForm>) => onChange({ ...form, ...patch });
  return <fieldset className="space-y-3 rounded-xl border border-white/10 p-4">
    <legend className="px-1 text-sm font-medium text-slate-200">
      <label className="flex items-center gap-2"><input type="checkbox" checked={form.on} onChange={(e) => set({ on: e.target.checked })} />Goal job</label>
    </legend>
    {!form.on ? <p className="text-xs text-slate-500">Repeat iterations on one branch until a check passes or a cap is reached, then open one pull request for you to merge.</p> : <>
      <div><label htmlFor="goal-mode" className={LABEL}>Stop when</label>
        <select id="goal-mode" value={form.mode} onChange={(e) => set({ mode: e.target.value as GoalForm["mode"] })} className={FIELD}>
          <option value="check">a command exits 0</option>
          <option value="metric">a metric reaches a target</option>
        </select></div>
      <div><label htmlFor="goal-command" className={LABEL}>{form.mode === "check" ? "Stop command" : "Metric command"}</label>
        <input id="goal-command" value={form.command} onChange={(e) => set({ command: e.target.value })} maxLength={2000}
          placeholder={form.mode === "check" ? "make check" : "python bench.py"} className={FIELD} />
        <p className="mt-1.5 text-xs text-slate-500">Runs in an isolated container without network after each iteration.{form.mode === "metric" ? " The metric is the last output line that is one number." : ""}</p></div>
      {form.mode === "metric" && <div className="grid grid-cols-2 gap-3">
        <div><label htmlFor="goal-target" className={LABEL}>Target</label>
          <input id="goal-target" inputMode="decimal" value={form.target} onChange={(e) => set({ target: e.target.value })} className={FIELD} /></div>
        <div><label htmlFor="goal-direction" className={LABEL}>Done when the metric is</label>
          <select id="goal-direction" value={form.direction} onChange={(e) => set({ direction: e.target.value as GoalForm["direction"] })} className={FIELD}>
            <option value="min">at most the target</option>
            <option value="max">at least the target</option>
          </select></div>
        <div className="col-span-2"><label htmlFor="goal-keep" className={LABEL}>Iterations that make the metric worse</label>
          <select id="goal-keep" value={form.keep} onChange={(e) => set({ keep: e.target.value as GoalForm["keep"] })} className={FIELD}>
            <option value="all">commit them anyway</option>
            <option value="best">discard them</option>
          </select>
          <p className="mt-1.5 text-xs text-slate-500">Discarded iterations are measured but never committed; the next one starts from the best so far.</p></div>
      </div>}
      <div className="grid grid-cols-3 gap-3">
        <div><label htmlFor="goal-iterations" className={LABEL}>Iterations</label>
          <input id="goal-iterations" inputMode="numeric" value={form.iterations} onChange={(e) => set({ iterations: e.target.value })} className={FIELD} /></div>
        <div><label htmlFor="goal-minutes" className={LABEL}>Minutes</label>
          <input id="goal-minutes" inputMode="numeric" value={form.minutes} onChange={(e) => set({ minutes: e.target.value })} className={FIELD} /></div>
        <div><label htmlFor="goal-tokens" className={LABEL}>Token budget</label>
          <input id="goal-tokens" inputMode="numeric" placeholder="No limit" value={form.tokens} onChange={(e) => set({ tokens: e.target.value })} className={FIELD} /></div>
      </div>
      <p className="text-xs text-slate-500">A goal job always stops at the usage gate.</p>
    </>}
  </fieldset>;
}

/** The three usage gate choices for one job; "inherit" names what the agent allows. */
export function PastGateSelect({ id, value, agentAllows, onChange, disabled, className }:
  { id: string; value: PastGate; agentAllows: boolean; onChange: (value: PastGate) => void; disabled?: boolean; className?: string }) {
  return <select id={id} value={value} disabled={disabled} onChange={(e) => onChange(e.target.value as PastGate)} className={className}>
    <option value="inherit">Agent's setting ({agentAllows ? "runs past the gate" : "stops at the gate"})</option>
    <option value="on">Run past the gate until the vendor refuses</option>
    <option value="off">Stop at the usage gate</option>
  </select>;
}

export function NewTask({ contact, onCreated }: { contact: Contact; onCreated: (t: Thread) => void }) {
  const [repo, setRepo] = useState("");
  const [instruction, setInstruction] = useState("");
  const [pastGate, setPastGate] = useState<PastGate>("inherit");
  const [goal, setGoal] = useState<GoalForm>(NO_GOAL);
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!instruction.trim()) return;
    setSending(true);
    api.create(contact.id, repo.trim(), instruction, goal.on ? "off" : pastGate, goalInput(goal))
      .then((t) => { setInstruction(""); setError(""); setGoal(NO_GOAL); onCreated(t); })
      .catch((err) => setError(err.message))
      .finally(() => setSending(false));
  };
  return <form onSubmit={submit} className="space-y-5">
    <div><label htmlFor="new-task-repo" className="mb-2 block text-sm font-medium text-slate-200">Repository <span className="font-normal text-slate-500">· optional</span></label>
      <input id="new-task-repo" aria-label="Repository" placeholder="owner/repo" value={repo} onChange={(e) => setRepo(e.target.value)}
        className="h-11 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 text-sm text-white outline-none placeholder:text-slate-500 focus:border-violet-300/60" />
      <p className="mt-1.5 text-xs text-slate-500">Leave empty to create a new repository.</p></div>
    <div><label htmlFor="new-task-instruction" className="mb-2 block text-sm font-medium text-slate-200">What should the agent do?</label>
      <textarea id="new-task-instruction" aria-label="Instruction" placeholder="Describe the outcome you want…" value={instruction}
        onChange={(e) => setInstruction(e.target.value)} rows={5} maxLength={8000}
        className="w-full resize-y rounded-xl border border-white/10 bg-(--surface-input) px-3 py-3 text-sm leading-6 text-white outline-none placeholder:text-slate-500 focus:border-violet-300/60" /></div>
    <GoalFields form={goal} onChange={setGoal} />
    {contact.tier !== "local" && !goal.on && <div><label htmlFor="new-task-usage-gate" className="mb-2 block text-sm font-medium text-slate-200">Usage gate</label>
      <PastGateSelect id="new-task-usage-gate" value={pastGate} agentAllows={Boolean(contact.past_usage_gate)} onChange={setPastGate}
        className="h-11 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 text-sm text-white outline-none focus:border-violet-300/60" />
      <p className="mt-1.5 text-xs text-slate-500">Past the gate, the job keeps using frontier usage until the vendor refuses, then waits for the reset.</p></div>}
    {error && <p className="text-sm text-rose-300" role="alert">{error}</p>}
    <button disabled={sending || !instruction.trim()} className="flex h-11 w-full items-center justify-center gap-2 rounded-xl bg-violet-400 font-semibold text-slate-950 hover:bg-violet-300 disabled:cursor-not-allowed disabled:opacity-50">
      {sending ? "Starting…" : goal.on ? "Start goal job" : "Start task"}<ArrowRight size={17} aria-hidden="true" />
    </button>
  </form>;
}
