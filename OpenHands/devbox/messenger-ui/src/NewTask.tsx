import { FormEvent, useState } from "react";
import { ArrowRight } from "lucide-react";
import { api, Contact, Thread } from "./api";

export function NewTask({ contact, onCreated }: { contact: Contact; onCreated: (t: Thread) => void }) {
  const [repo, setRepo] = useState("");
  const [instruction, setInstruction] = useState("");
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!instruction.trim()) return;
    setSending(true);
    api.create(contact.id, repo.trim(), instruction).then((t) => { setInstruction(""); setError(""); onCreated(t); })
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
    {error && <p className="text-sm text-rose-300" role="alert">{error}</p>}
    <button disabled={sending || !instruction.trim()} className="flex h-11 w-full items-center justify-center gap-2 rounded-xl bg-violet-400 font-semibold text-slate-950 hover:bg-violet-300 disabled:cursor-not-allowed disabled:opacity-50">
      {sending ? "Starting…" : "Start task"}<ArrowRight size={17} aria-hidden="true" />
    </button>
  </form>;
}
