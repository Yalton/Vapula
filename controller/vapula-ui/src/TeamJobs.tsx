import { Dispatch, FormEvent, SetStateAction, useEffect, useRef, useState } from "react";
import { ArrowRight, Plus, X } from "lucide-react";
import { ApiError, api, changeTeam, Contact, createRepository, createTeamJob, isAuthLost, resolveRepository, StandingTeam, standingTeams, Team, teamJobs, teamLimits, Thread } from "./api";
import { FieldMessage, type FieldError } from "./FieldMessage";
import { defaultTeam, TeamForm, useTeamLimits } from "./TeamForm";
import { fullTime, relativeTime, when } from "./time";

const input = "w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 text-sm text-white outline-none placeholder:text-slate-500 focus:border-violet-300/60";

const titleOf = (t: Thread) => (t.instruction ?? "").split("\n")[0];
/** "needs-you" reads "needs you"; direct thread states use underscores, team job states hyphens. */
export function stateLabel(state: string) {
  return state === "usage-wait" ? "waiting for usage reset" : state.replace(/[-_]/g, " ");
}

/** The first selected repository is the job's main checkout; the rest extend its scope. */
function RepoChoice({ chosen, onChosen, onBusyChange, error, onAuthLost, maxRepos }: { chosen: string[];
  onChosen: Dispatch<SetStateAction<string[]>>; onBusyChange: (busy: boolean) => void;
  error: FieldError | null; onAuthLost: () => void; maxRepos: number }) {
  const [query, setQuery] = useState("");
  const [searched, setSearched] = useState("");
  const [matches, setMatches] = useState<string[]>([]);
  const [createTarget, setCreateTarget] = useState<string | null>(null);
  const [lookupError, setLookupError] = useState("");
  const [busy, setBusy] = useState(false);
  const mounted = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const markBusy = (value: boolean) => { setBusy(value); onBusyChange(value); };
  const add = (repo: string) => {
    if (!mounted.current) return;
    onChosen((current) => current.length < maxRepos && !current.includes(repo) ? [...current, repo] : current);
    setQuery("");
    setSearched("");
    setMatches([]);
    setCreateTarget(null);
    setLookupError("");
  };
  const find = async () => {
    const name = query.trim();
    if (!name || busy || chosen.length >= maxRepos) return;
    markBusy(true);
    setSearched(name);
    setMatches([]);
    setCreateTarget(null);
    setLookupError("");
    try {
      const result = await resolveRepository(name);
      if (!mounted.current) return;
      if (result.matches.length === 1) add(result.matches[0]);
      else if (result.matches.length > 1) setMatches(result.matches);
      else setCreateTarget(result.create_target);
    } catch (err) {
      if (!mounted.current) return;
      if (isAuthLost(err)) onAuthLost();
      else setLookupError(err instanceof Error ? err.message : "Could not search Gitea.");
    } finally {
      if (mounted.current) markBusy(false);
    }
  };
  const create = async () => {
    if (!createTarget || busy) return;
    markBusy(true);
    setLookupError("");
    try {
      const result = await createRepository(searched);
      if (!mounted.current) return;
      add(result.repo);
    } catch (err) {
      if (!mounted.current) return;
      if (isAuthLost(err)) onAuthLost();
      else setLookupError(err instanceof Error ? err.message : "Could not create the repository.");
    } finally {
      if (mounted.current) markBusy(false);
    }
  };
  return <fieldset>
    <legend className="mb-1 block text-sm font-medium text-slate-200">Where should the team work?</legend>
    <p className="mb-3 text-xs text-slate-400">Leave this blank to create a private repository from your task when the job starts. Or find a writable Gitea repository by name; add up to {maxRepos} if the task spans repos.</p>
    <div className="mb-2 space-y-1.5">
      {chosen.map((repo, index) => <div key={repo} className="flex items-center gap-2 rounded-lg border border-white/10 px-3 py-2 text-sm text-slate-200">
        <span className="min-w-0 flex-1 truncate">{repo}</span>
        <span className="text-xs text-slate-400">{index === 0 ? "Main" : "Additional"}</span>
        <button type="button" aria-label={`Remove ${repo}`} onClick={() => onChosen((current) => current.filter((r) => r !== repo))}
          className="rounded p-0.5 text-slate-400 hover:text-white"><X size={15} aria-hidden="true" /></button>
      </div>)}
    </div>
    <label htmlFor="team-repo-entry" className="mb-1 block text-xs font-medium text-slate-300">
      {chosen.length ? "Find another repository" : "Find main repository"}</label>
    <div className="mt-2 flex gap-2">
      <input id="team-repo-entry" placeholder="team-lab-docs or owner/repo" value={query}
        onChange={(e) => { setQuery(e.target.value); setSearched(""); setMatches([]); setCreateTarget(null); setLookupError(""); }}
        disabled={busy || chosen.length >= maxRepos}
        onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); void find(); } }} className={`${input} h-10`} />
      <button type="button" onClick={() => void find()} disabled={!query.trim() || busy || chosen.length >= maxRepos}
        className="shrink-0 rounded-xl border border-white/10 px-3 text-sm text-slate-200 hover:bg-white/5 disabled:opacity-50">{busy ? "Working…" : "Find"}</button>
    </div>
    {matches.length > 1 && <div className="mt-3 space-y-1 text-sm" role="group" aria-label="Matching repositories">
      <p className="text-slate-300">More than one writable repo has that name. Choose one:</p>
      {matches.map((repo) => <button key={repo} type="button" onClick={() => add(repo)}
        className="block w-full rounded-lg border border-white/10 px-3 py-2 text-left text-slate-200 hover:bg-white/5">{repo}</button>)}
    </div>}
    {searched && !matches.length && createTarget && <div className="mt-3 rounded-xl border border-white/10 p-3 text-sm text-slate-200">
      <p>No writable repository named <strong>{searched}</strong> was found. Create private <strong>{createTarget}</strong>?</p>
      <button type="button" onClick={() => void create()} disabled={busy}
        className="mt-2 rounded-lg bg-violet-400 px-3 py-2 font-medium text-slate-950 disabled:opacity-50">Create repository</button>
    </div>}
    {searched && !matches.length && !createTarget && !lookupError && !busy &&
      <p className="mt-2 text-sm text-slate-300">No writable repository matched. Enter a short name to create a new repository.</p>}
    {lookupError && <p className="mt-2 text-sm text-rose-300" role="alert">{lookupError}</p>}
    <FieldMessage error={error} field="repos" name="repos" />
  </fieldset>;
}

function NewTeamJob({ contacts, onCreated, onAuthLost }:
  { contacts: Contact[]; onCreated: (t: Thread) => void; onAuthLost: () => void }) {
  const [instruction, setInstruction] = useState("");
  const [chosen, setChosen] = useState<string[]>([]);
  const [standingTeamId, setStandingTeamId] = useState("main");
  const [savedTeams, setSavedTeams] = useState<StandingTeam[]>([]);
  const [team, setTeam] = useState<Team | null>(null);
  const [error, setError] = useState<FieldError | null>(null);
  const [sending, setSending] = useState(false);
  const [repoBusy, setRepoBusy] = useState(false);
  const [specFiles, setSpecFiles] = useState<File[]>([]);
  const [uploadError, setUploadError] = useState("");
  const [created, setCreated] = useState<{ thread: Thread; note: string } | null>(null);
  useEffect(() => {
    Promise.all([api.settings(), standingTeams(), teamLimits()]).then(([s, saved, known]) => {
      setSavedTeams(saved);
      setTeam(saved.find((item) => item.id === "main")?.team ?? s.team ?? defaultTeam(contacts, s.fleet.max_direct_workers, known.builders));
    })
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); });
  }, []);
  const limits = useTeamLimits();  // after the settings read above, so it reuses that reply
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (repoBusy || created) return;
    setError(null);
    setSending(true);
    // A null team (settings still loading) asks the server for the saved default team.
    Promise.all(specFiles.map(async (file) => {
      const bytes = new Uint8Array(await file.arrayBuffer());
      let binary = "";
      for (let offset = 0; offset < bytes.length; offset += 0x8000) binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
      return { name: file.name, content_b64: btoa(binary) };
    })).then((uploads) => createTeamJob(instruction, chosen, team, standingTeamId.trim().toLowerCase(), uploads))
      .then(({ thread, spec_upload_note }) => {
        if (specFiles.length > 0 && spec_upload_note) setCreated({ thread, note: spec_upload_note });
        else onCreated(thread);
      })
      .catch((err) => {
        if (isAuthLost(err)) onAuthLost();
        else {
          const field = err instanceof ApiError ? err.field : "";
          if (field === "spec_uploads") setUploadError(err.message);
          else setError({ field, message: err.message });
        }
      })
      .finally(() => setSending(false));
  };
  const selectSpecFiles = (files: FileList | null) => {
    const selected = Array.from(files ?? []);
    const zipCount = selected.filter((file) => file.name.toLowerCase().endsWith(".zip")).length;
    const supported = selected.every((file) => /\.(zip|md|markdown|txt)$/i.test(file.name));
    if (!supported) { setUploadError("Choose .zip, .md, .markdown, or .txt files."); setSpecFiles([]); return; }
    if ((zipCount > 0 && (zipCount !== 1 || selected.length !== 1))) {
      setUploadError("Choose one ZIP file, or one or more Markdown/text files."); setSpecFiles([]); return;
    }
    setUploadError("");
    setSpecFiles(selected);
  };
  const teamError = error?.field.startsWith("team.") ?? false;
  const placed = error && (["instruction", "repos"].includes(error.field) || teamError);
  if (created) return <div className="space-y-4" role="status">
    <p className="text-sm text-emerald-200">Team job created.</p>
    {created.note && <p className="rounded-xl border border-amber-300/20 bg-amber-400/10 p-3 text-sm text-amber-100" role="alert">{created.note}</p>}
    <button type="button" onClick={() => onCreated(created.thread)} className="flex h-11 w-full items-center justify-center gap-2 rounded-xl bg-violet-400 font-semibold text-slate-950 hover:bg-violet-300">Open team job<ArrowRight size={17} aria-hidden="true" /></button>
  </div>;
  return <form onSubmit={submit} className="space-y-5">
    <div><label htmlFor="team-instruction" className="mb-2 block text-sm font-medium text-slate-200">What should the team build?</label>
      <textarea id="team-instruction" placeholder="Describe the outcome you want…" value={instruction}
        onChange={(e) => setInstruction(e.target.value)} rows={5} maxLength={limits.instruction_length} className={`${input} resize-y py-3 leading-6`} />
      <FieldMessage error={error} field="instruction" name="instruction" /></div>
    <div><label htmlFor="team-spec-uploads" className="mb-1 block text-sm font-medium text-slate-200">Specifications (optional)</label>
      <input id="team-spec-uploads" type="file" multiple accept=".zip,.md,.markdown,.txt" onChange={(e) => selectSpecFiles(e.target.files)}
        className="block w-full text-sm text-slate-300 file:mr-3 file:rounded-lg file:border-0 file:bg-white/10 file:px-3 file:py-2 file:text-slate-100" />
      <p className="mt-1 text-xs text-slate-400">Attach one ZIP archive or one or more Markdown/text files.</p>
      {specFiles.length > 0 && <p className="mt-1 text-xs text-slate-300">Selected: {specFiles.map((file) => file.name).join(", ")}</p>}
      {uploadError && <p className="mt-1 text-sm text-rose-300" role="alert">{uploadError}</p>}
      <FieldMessage error={error} field="spec_uploads" name="spec_uploads" />
    </div>
    <div><label htmlFor="standing-team-id" className="mb-1 block text-sm font-medium text-slate-200">Standing team workspace</label>
      <input id="standing-team-id" list="saved-standing-teams" value={standingTeamId}
        onChange={(e) => {
          const id = e.target.value.toLowerCase();
          setStandingTeamId(id);
          const saved = savedTeams.find((item) => item.id === id);
          if (saved) setTeam(saved.team);
        }} required maxLength={32}
        pattern="[a-z][a-z0-9-]{0,31}" placeholder="main" className={`${input} h-10`} />
      <datalist id="saved-standing-teams">{savedTeams.map((item) => <option key={item.id} value={item.id} label={`${item.id} · ${item.context_count} saved jobs`} />)}</datalist>
      <p className="mt-1 text-xs text-slate-400">Choose a saved workspace to reuse its roster, or enter a new lowercase id. Defaults to main.</p>
    </div>
    <RepoChoice chosen={chosen} onChosen={setChosen} onBusyChange={setRepoBusy} error={error} onAuthLost={onAuthLost}
      maxRepos={limits.repos} />
    {/* A refused role opens the section so its message shows in place. */}
    <details open={teamError || undefined} className="rounded-xl border border-white/10 px-3 py-2">
      <summary className="cursor-pointer text-sm font-medium text-slate-200">Team</summary>
      <div className="mt-3">{team ? <TeamForm agents={contacts} value={team} onChange={setTeam} error={error} limits={limits} />
        : <p className="text-xs text-slate-500" role="status">Loading the default team…</p>}</div>
    </details>
    {error && !placed && <p className="text-sm text-rose-300" role="alert">{error.message}</p>}
    <button disabled={sending || repoBusy} className="flex h-11 w-full items-center justify-center gap-2 rounded-xl bg-violet-400 font-semibold text-slate-950 hover:bg-violet-300 disabled:cursor-not-allowed disabled:opacity-50">
      {sending ? "Starting…" : "Start"}<ArrowRight size={17} aria-hidden="true" />
    </button>
  </form>;
}

export function TeamJobs({ contacts, selected, onSelect, onAuthLost }:
  { contacts: Contact[]; selected: Thread | null; onSelect: (t: Thread) => void; onAuthLost: () => void }) {
  const [jobs, setJobs] = useState<Thread[]>([]);
  const [error, setError] = useState("");
  const [composing, setComposing] = useState(false);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const newJobButtonRef = useRef<HTMLButtonElement>(null);
  const load = () => teamJobs()
    .then(({ threads }) => { setJobs(threads); setError(""); })
    .catch((err) => { if (isAuthLost(err)) onAuthLost(); else setError(`Could not load team jobs: ${err.message}`); });
  useEffect(() => {
    load();
    const t = setInterval(load, 5000);
    return () => clearInterval(t);
  }, []);
  useEffect(() => {
    if (composing && dialogRef.current && !dialogRef.current.open) {
      dialogRef.current.showModal();
      dialogRef.current.querySelector("textarea")?.focus();
    }
  }, [composing]);
  return <section className="flex h-full min-h-0 flex-col border-r border-white/8 bg-(--surface-sidebar)">
    <header className="border-b border-white/8 px-5 pb-5 pt-6">
      <div className="flex items-start justify-between gap-3">
        <div><div className="text-xs font-medium uppercase tracking-[.15em] text-violet-300">Teams</div>
          <h1 className="mt-1 text-2xl font-semibold tracking-tight text-white">Team jobs</h1>
          <p className="mt-1 text-xs text-slate-400">A lead splits the work into pieces for builders.</p></div>
        <button ref={newJobButtonRef} onClick={() => setComposing(true)} aria-label="New team job" title="New team job"
          className="flex h-9 w-9 items-center justify-center rounded-xl bg-violet-400 text-slate-950 transition hover:bg-violet-300"><Plus size={20} /></button>
      </div>
    </header>
    {error && <p className="px-5 py-3 text-sm text-rose-300" role="alert">{error}</p>}
    <ul className="min-h-0 flex-1 space-y-1 overflow-y-auto px-2 py-3">
      {jobs.map((t) => <li key={t.id}><button onClick={() => onSelect(t)}
        aria-current={selected?.id === t.id ? "page" : undefined}
        className={`w-full rounded-2xl px-3 py-3 text-left transition ${selected?.id === t.id ? "bg-(--surface-selected) ring-1 ring-violet-300/20" : "hover:bg-white/5"}`}>
        <span className="flex items-start justify-between gap-2">
          <span className="line-clamp-2 text-sm font-medium leading-5 text-slate-100">{titleOf(t)}</span>
          <span className={`state-pill state-${t.state} shrink-0`}>{stateLabel(t.state)}</span>
        </span>
        <span className="mt-2 flex items-center gap-2 text-xs text-slate-400"><span className="truncate">{t.repo}</span>
          {t.api_client && <span className="shrink-0 rounded-full border border-sky-300/20 bg-sky-400/10 px-2 py-0.5 text-[11px] text-sky-200" title={`Submitted by API client ${t.api_client}`}>via {t.api_client}</span>}
          <time dateTime={t.updated_at} title={`Updated ${fullTime(when(t.updated_at))}`} className="ml-auto shrink-0 text-[11px] text-slate-500">{relativeTime(when(t.updated_at))}</time></span>
        {t.reason && <span className="mt-2 block break-words text-xs text-amber-200">{t.reason}</span>}
        {(t.pieces_total ?? 0) > 0 && <span className="mt-2 block text-[11px] text-slate-500">{t.pieces_merged ?? 0}/{t.pieces_total} pieces merged</span>}
      </button></li>)}
      {jobs.length === 0 && <li className="px-5 py-10 text-center text-sm text-slate-500">No team jobs yet. Start one to begin.</li>}
    </ul>
    {composing && <dialog ref={dialogRef} onClose={() => { setComposing(false); requestAnimationFrame(() => newJobButtonRef.current?.focus()); }} aria-label="New team job"
      className="m-auto max-h-[calc(100dvh-2rem)] w-[min(32rem,calc(100vw-2rem))] overflow-y-auto rounded-3xl border border-white/10 bg-(--surface-dialog) p-6 text-slate-100 shadow-2xl shadow-black/50 backdrop:bg-(--scrim)/80 backdrop:backdrop-blur-sm">
        <div className="mb-5 flex items-center justify-between"><div><div className="text-xs uppercase tracking-[.15em] text-violet-300">Start a team job</div><h2 className="mt-1 text-xl font-semibold">New team job</h2></div>
          <button onClick={() => dialogRef.current?.close()} aria-label="Close new team job" className="rounded-lg p-2 text-slate-400 hover:bg-white/5 hover:text-white"><X size={18} /></button></div>
        <NewTeamJob contacts={contacts} onAuthLost={onAuthLost} onCreated={(t) => { setComposing(false); load(); onSelect(t); }} />
    </dialog>}
  </section>;
}

/** The job's team and repositories, changed in a dialog; the server's field errors show under their fields.
 * Only for a job that has a team: the caller hides it otherwise. */
export function ChangeTeam({ thread, contacts, onSaved, onAuthLost }:
  { thread: Thread; contacts: Contact[]; onSaved: (t: Thread) => void; onAuthLost: () => void }) {
  const [open, setOpen] = useState(false);
  const [team, setTeam] = useState<Team | null>(null);
  const [chosen, setChosen] = useState<string[]>([]);
  const [error, setError] = useState<FieldError | null>(null);
  const [saving, setSaving] = useState(false);
  const [repoBusy, setRepoBusy] = useState(false);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const limits = useTeamLimits();
  useEffect(() => {
    if (open && dialogRef.current && !dialogRef.current.open) dialogRef.current.showModal();
  }, [open]);
  const start = () => {
    const current = thread.repos ?? [thread.repo];
    setTeam(thread.team ?? null);
    setChosen(current);
    setRepoBusy(false);
    setError(null);
    setOpen(true);
  };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!team || repoBusy) return;
    setSaving(true);
    changeTeam(thread.id, team, chosen).then(({ thread: saved }) => { onSaved(saved); dialogRef.current?.close(); })
      .catch((err) => {
        if (isAuthLost(err)) onAuthLost();
        else setError({ field: err instanceof ApiError ? err.field : "", message: err.message });
      })
      .finally(() => setSaving(false));
  };
  const placed = error && (error.field === "repos" || error.field.startsWith("team."));
  return <>
    <button ref={buttonRef} onClick={start} className="inline-flex items-center gap-1.5 rounded-xl border border-white/10 px-3 py-2 text-xs text-slate-200 hover:bg-white/5">Change team</button>
    {open && <dialog ref={dialogRef} onClose={() => { setOpen(false); requestAnimationFrame(() => buttonRef.current?.focus()); }} aria-label="Change team"
      className="m-auto max-h-[calc(100dvh-2rem)] w-[min(32rem,calc(100vw-2rem))] overflow-y-auto rounded-3xl border border-white/10 bg-(--surface-dialog) p-6 text-slate-100 shadow-2xl shadow-black/50 backdrop:bg-(--scrim)/80 backdrop:backdrop-blur-sm">
      <div className="mb-5 flex items-center justify-between"><div><div className="text-xs uppercase tracking-[.15em] text-violet-300">This job only</div><h2 className="mt-1 text-xl font-semibold">Change team</h2></div>
        <button onClick={() => dialogRef.current?.close()} aria-label="Close change team" className="rounded-lg p-2 text-slate-400 hover:bg-white/5 hover:text-white"><X size={18} /></button></div>
      {/* noValidate: the server's limits and messages are the ones that count. */}
      <form onSubmit={submit} noValidate className="space-y-5">
        {team && <TeamForm agents={contacts} value={team} onChange={setTeam} error={error} limits={limits} />}
        <RepoChoice chosen={chosen} onChosen={setChosen} onBusyChange={setRepoBusy} error={error} onAuthLost={onAuthLost}
          maxRepos={limits.repos} />
        {error && !placed && <p className="text-sm text-rose-300" role="alert">{error.message}</p>}
        <button disabled={saving || !team || repoBusy} className="flex h-11 w-full items-center justify-center rounded-xl bg-violet-400 font-semibold text-slate-950 hover:bg-violet-300 disabled:cursor-not-allowed disabled:opacity-50">
          {saving ? "Saving…" : "Save team"}</button>
      </form>
    </dialog>}
  </>;
}
