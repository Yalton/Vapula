import { FormEvent, useEffect, useRef, useState } from "react";
import { ExternalLink, Plus, RefreshCw, ShieldCheck, Trash2, X } from "lucide-react";
import { api, isAuthLost, MaintainedRepo, MaintenanceEcosystem, MaintenanceIssue, MaintenancePreview } from "./api";

type Settings = { upstream?: string; security_scan: "daily" | "weekly";
  upkeep_scan: "weekly" | "monthly"; max_new_issues: number;
  ecosystem?: MaintenanceEcosystem; verify_command?: string };

const ECOSYSTEM_NAMES: Record<MaintenanceEcosystem, string> = { go: "Go", python: "Python" };

/** What a repository's dependency count counts; neutral when the ecosystem is not known. */
function dependencyLabel(ecosystem?: MaintenanceEcosystem) {
  return ecosystem === "python" ? "Python packages" : ecosystem === "go" ? "Go modules" : "dependencies";
}

function when(value?: string) {
  if (!value) return "Not scanned yet";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

// Enrollment is hidden until repository maintenance is real (vap-ygek.2):
// the enroll route reports a scan that never ran, so the owner ruled on
// 2026-12-13 to take the action away rather than show a fake result.
const ENROLLMENT_OPEN = false;

export function MaintainedRepos({ onAuthLost }: { onAuthLost: () => void }) {
  const [repos, setRepos] = useState<Record<string, MaintainedRepo>>({});
  const [giteaUrl, setGiteaUrl] = useState("");
  const [selected, setSelected] = useState("");
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [issues, setIssues] = useState<MaintenanceIssue[]>([]);
  const [issuesLoading, setIssuesLoading] = useState(false);
  const [issuesError, setIssuesError] = useState("");
  const [refreshCount, setRefreshCount] = useState(0);
  const [adding, setAdding] = useState(false);
  const [name, setName] = useState("");
  const [preview, setPreview] = useState<MaintenancePreview | null>(null);
  const [checking, setChecking] = useState(false);
  const previewRequest = useRef(0);
  const [saving, setSaving] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [settings, setSettings] = useState<Settings>({ security_scan: "daily", upkeep_scan: "monthly", max_new_issues: 5 });

  const refresh = () => {
    setLoading(true);
    api.maintenanceRepos().then((reply) => {
      setRepos(reply.repos); setGiteaUrl(reply.gitea_url); setError("");
      setRefreshCount((value) => value + 1);
      setSelected((current) => current || Object.keys(reply.repos).sort()[0] || "");
    }).catch((err) => {
      if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "Could not load maintained repositories.");
    }).finally(() => setLoading(false));
  };
  useEffect(() => { refresh(); const timer = setInterval(refresh, 30000); return () => clearInterval(timer); }, []);
  useEffect(() => {
    let active = true;
    setIssues([]); setIssuesError(""); setIssuesLoading(false);
    if (selected && repos[selected] && ["maintained", "scan-failed"].includes(repos[selected].status)) {
      const requested = selected;
      setIssuesLoading(true);
      api.maintenanceIssues(requested).then((reply) => {
        if (active && selectedRef.current === requested) setIssues(reply.issues);
      }).catch((err) => {
        if (active && selectedRef.current === requested) {
          if (isAuthLost(err)) onAuthLost(); else setIssuesError("Could not load Gitea issues.");
        }
      }).finally(() => { if (active && selectedRef.current === requested) setIssuesLoading(false); });
    }
    return () => { active = false; };
  }, [selected, repos[selected]?.status, refreshCount]);
  const closeAdd = () => { previewRequest.current++; setAdding(false); setPreview(null); setChecking(false); };
  useEffect(() => {
    if (!adding) return;
    const escape = (event: KeyboardEvent) => { if (event.key === "Escape" && !saving) closeAdd(); };
    window.addEventListener("keydown", escape);
    return () => window.removeEventListener("keydown", escape);
  }, [adding, saving]);

  const check = async () => {
    const request = ++previewRequest.current;
    setChecking(true); setError(""); setPreview(null);
    try {
      const result = await api.maintenancePreview(name.trim());
      if (request !== previewRequest.current) return;
      setPreview(result);
      setSettings((current) => ({ ...current, ...(result.upstream ? { upstream: result.upstream } : {}),
        ecosystem: result.ecosystem ?? undefined, verify_command: result.verify_command }));
    } catch (err) {
      if (request === previewRequest.current) {
        if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "Could not check repository.");
      }
    } finally { if (request === previewRequest.current) setChecking(false); }
  };
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!preview || saving) return;
    setSaving(true); setError("");
    try {
      const { verify_command, ...rest } = settings;
      await api.enrollMaintenance(preview.repo, rest.ecosystem === "python" ? { ...rest, verify_command } : rest);
      setSelected(preview.repo); closeAdd(); setName(""); refresh();
    } catch (err) {
      if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "Could not open enrollment PR.");
    } finally { setSaving(false); }
  };
  const stop = async () => {
    if (!selected || stopping || !window.confirm(`Stop new Fleet maintenance work for ${selected} and open an unenrollment PR?`)) return;
    setStopping(true); setError("");
    try {
      await api.unenrollMaintenance(selected);
      refresh();
    } catch (err) {
      if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "Could not open unenrollment PR.");
    } finally { setStopping(false); }
  };
  const removeRepo = async (repo: string) => {
    if (!window.confirm(`Remove ${repo} from the Maintained repos list?`)) return;
    setError("");
    try {
      await api.removeMaintenanceRepo(repo);
      setRepos((prev) => {
        const next = { ...prev };
        delete next[repo];
        return next;
      });
      if (selected === repo) setSelected("");
    } catch (err) {
      if (isAuthLost(err)) onAuthLost(); else setError(err instanceof Error ? err.message : "Could not remove repository.");
    }
  };
  const names = Object.keys(repos).sort((a, b) => a.localeCompare(b));
  const current = repos[selected];
  const repoUrl = giteaUrl && selected ? `${giteaUrl}/${selected}` : "";
  return <div className="col-span-2 flex min-h-0 min-w-0 bg-(--surface-main) max-sm:col-span-1 max-sm:flex-col">
    <section className="flex w-[22rem] shrink-0 flex-col border-r border-white/8 bg-(--surface-band) max-sm:max-h-[55dvh] max-sm:w-full max-sm:border-b" aria-label="Maintained repositories">
      <header className="flex items-center justify-between gap-3 border-b border-white/8 px-5 py-5">
        <div><div className="text-[11px] font-semibold uppercase tracking-[.16em] text-violet-300">Repositories</div>
          <h1 className="mt-1 text-xl font-semibold text-white">Maintained repos</h1>
          {!ENROLLMENT_OPEN && <p role="note" className="mt-2 text-sm leading-5 text-amber-200">Adding repositories is off for now: dependency scans do not work yet.</p>}</div>
        {ENROLLMENT_OPEN && <button type="button" onClick={() => { setAdding(true); setError(""); }} aria-label="Add repository" title="Add repository"
          className="rounded-xl bg-violet-400/15 p-2.5 text-violet-200 hover:bg-violet-400/25"><Plus size={20} /></button>}
      </header>
      <div className="min-h-0 flex-1 overflow-y-auto px-3 py-3">
        {loading && names.length === 0 && <p className="px-2 py-4 text-sm text-slate-400">Loading repositories…</p>}
        {!loading && names.length === 0 && <div className="px-3 py-7 text-sm leading-6 text-slate-400">
          <ShieldCheck className="mb-4 text-violet-300" size={28} />
          {ENROLLMENT_OPEN ? "Add a Go or Python repository to propose maintenance settings. Scanning starts after you merge the enrollment PR." :
            "No maintained repositories."}
        </div>}
        {names.map((repo) => <button key={repo} type="button" onClick={() => setSelected(repo)}
          aria-current={selected === repo ? "page" : undefined}
          className={`mb-1 w-full rounded-xl px-3 py-3 text-left ${selected === repo ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
          <span className="block truncate text-sm font-semibold text-slate-100">{repo}</span>
          <span className="mt-1 block text-xs text-slate-400">{repos[repo].status === "pending" ? "Pending owner review" :
            repos[repo].status === "scan-failed" ? "Scan failed" :
            repos[repo].status === "setup-closed" ? "Enrollment PR closed" :
            repos[repo].status === "unenroll-pending" ? "Maintenance paused" :
            repos[repo].status === "unenrolled" ? "Unenrolled" : "Maintained"}</span>
        </button>)}
      </div>
      <button type="button" onClick={refresh} className="flex items-center gap-2 border-t border-white/8 px-5 py-3 text-xs text-slate-400 hover:text-white max-sm:mx-3 max-sm:mb-3 max-sm:justify-center max-sm:rounded-lg max-sm:border max-sm:border-white/12 max-sm:bg-white/5 max-sm:py-2 max-sm:text-sm max-sm:text-slate-200">
        <RefreshCw size={14} /> Refresh
      </button>
    </section>
    <main className="min-w-0 flex-1 overflow-y-auto px-6 py-7">
      {current ? <div className="mx-auto max-w-3xl">
        <div className="flex items-start justify-between gap-5">
          <div><p className="text-xs uppercase tracking-[.16em] text-violet-300">Repository maintenance</p>
            <h2 className="mt-2 break-all text-2xl font-semibold text-white">{selected}</h2>
            <p className="mt-2 text-sm text-slate-400">{current.status === "pending" ?
              "Waiting for you to review and merge the enrollment PR." :
              current.status === "setup-closed" ? "The enrollment PR closed without merging; scanning did not start." :
              current.status === "unenroll-pending" ? "New scans and worker launches are paused. Review the unenrollment PR." :
              current.status === "unenrolled" ? "Maintenance is disabled on the default branch." :
              current.status === "scan-failed" ? "The latest scan failed; see the report below." :
              `Last security scan: ${when(current.last_scan)}${current.next_scan ? ` · Next due: ${when(current.next_scan)}` : ""}`}</p></div>
          {repoUrl && <a href={repoUrl} target="_blank" rel="noreferrer" className="flex shrink-0 items-center gap-1 text-sm text-violet-200 hover:underline">Gitea <ExternalLink size={14} /></a>}
        </div>
        {error && !adding && <p role="alert" className="mt-5 text-sm text-rose-300">{error}</p>}
        {current.status === "pending" && current.pr_url && <a href={current.pr_url} target="_blank" rel="noreferrer"
          className="mt-6 inline-flex items-center gap-2 rounded-xl border border-violet-300/20 bg-violet-300/10 px-4 py-3 text-sm text-violet-100 hover:bg-violet-300/15">
          Review enrollment PR #{current.pr_number} <ExternalLink size={14} /></a>}
        {current.status === "unenroll-pending" && current.unenroll_pr_url && <a href={current.unenroll_pr_url} target="_blank" rel="noreferrer"
          className="mt-6 inline-flex items-center gap-2 rounded-xl border border-violet-300/20 bg-violet-300/10 px-4 py-3 text-sm text-violet-100 hover:bg-violet-300/15">
          Review unenrollment PR #{current.unenroll_pr_number} <ExternalLink size={14} /></a>}
        {["maintained", "scan-failed"].includes(current.status) && <button type="button" onClick={stop} disabled={stopping}
          className="mt-6 block rounded-xl border border-rose-300/20 px-4 py-2 text-sm text-rose-200 hover:bg-rose-300/10 disabled:opacity-50">
          {stopping ? "Opening PR…" : "Stop maintaining this repo"}</button>}
        {!["maintained", "scan-failed"].includes(current.status) && <button type="button" onClick={() => removeRepo(selected)}
          className="mt-6 inline-flex items-center gap-1.5 rounded-xl border border-rose-300/20 px-4 py-2 text-sm text-rose-200 hover:bg-rose-300/10">
          <Trash2 size={14} aria-hidden="true" />Remove from list</button>}
        {["maintained", "scan-failed"].includes(current.status) && <div className="mt-6 flex gap-4 text-sm text-slate-300">
          <span>{current.modules ?? 0} {dependencyLabel(current.ecosystem)}</span><span>{current.deferred ?? 0} findings held for later scans</span>
        </div>}
        {["maintained", "scan-failed"].includes(current.status) && <section className="mt-9">
          <h3 className="text-sm font-semibold text-slate-200">Open maintenance issues</h3>
          {issuesError && <p role="alert" className="mt-2 text-sm text-rose-300">{issuesError}</p>}
          {issuesLoading && <p className="mt-2 text-sm text-slate-400">Loading issues…</p>}
          {issues.length === 0 && !issuesError && !issuesLoading && <p className="mt-2 text-sm text-slate-400">No open maintenance issues.</p>}
          <div className="mt-3 space-y-2">{issues.map((issue) => <a key={issue.number} href={issue.url} target="_blank" rel="noreferrer"
            className="block rounded-xl border border-white/8 bg-white/3 p-3 hover:bg-white/5">
            <span className="block text-sm text-violet-200">#{issue.number} {issue.title}</span>
            <span className="mt-1 block text-xs text-slate-400">{issue.summary}</span>
          </a>)}</div>
        </section>}
        <h3 className="mt-9 text-sm font-semibold text-slate-200">Activity</h3>
        <div className="mt-3 space-y-3">
          {current.events.length === 0 && <p className="rounded-xl border border-white/8 p-5 text-sm text-slate-400">The next scan will appear here.</p>}
          {[...current.events].reverse().map((event, index) => <article key={`${event.at}-${index}`} className="rounded-xl border border-white/8 bg-white/3 p-4">
            <div className="flex justify-between gap-3 text-sm"><strong className="text-slate-100">{event.text}</strong>
              <span className="shrink-0 text-xs text-slate-500">{when(event.at)}</span></div>
            {event.kind === "scan" && <p className="mt-2 text-xs text-slate-400">{event.modules} modules checked · {event.created} new issues · {event.deferred} deferred{event.upkeep_created ? " · upkeep issue opened" : ""}</p>}
            {event.evidence && <p className="mt-2 whitespace-pre-wrap text-xs leading-5 text-slate-400">{event.evidence}</p>}
            {event.new_issues?.map((issue) => <a key={issue.number} href={`${repoUrl}/issues/${issue.number}`} target="_blank" rel="noreferrer"
              className="mt-3 block text-sm text-violet-200 hover:underline">#{issue.number} {issue.id} in {issue.component} {issue.version} — {issue.reason}</a>)}
          </article>)}
        </div>
      </div> : names.length === 0 ? null : <div className="flex h-full items-center justify-center text-sm text-slate-400">Choose a maintained repository.</div>}
    </main>
    {ENROLLMENT_OPEN && adding && <div role="dialog" aria-modal="true" aria-label="Add maintained repository" className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4">
      <form onSubmit={submit} className="w-full max-w-lg rounded-2xl border border-white/10 bg-(--surface-band) p-6 shadow-2xl">
        <div className="flex items-start justify-between"><div><h2 className="text-xl font-semibold text-white">Add maintained repository</h2>
          <p className="mt-1 text-sm text-slate-400">Requires Gitea Actions and a CI workflow on the default or integration branch. Scanning starts after you merge the settings PR.</p></div>
          <button type="button" onClick={closeAdd} aria-label="Close" className="text-slate-400 hover:text-white"><X size={20} /></button></div>
        <label className="mt-6 block text-sm text-slate-200">Repository
          <input value={name} onChange={(e) => { previewRequest.current++; setName(e.target.value); setPreview(null); setChecking(false); }} placeholder="owner/name" autoFocus
            className="mt-2 w-full rounded-xl border border-white/15 bg-slate-950/50 px-3 py-2.5 text-white outline-none focus:border-violet-300" /></label>
        <button type="button" onClick={check} disabled={checking || !name.trim()}
          className="mt-3 text-sm text-violet-200 hover:underline disabled:opacity-50">{checking ? "Checking…" : "Check repository"}</button>
        {preview && <div className="mt-5 space-y-4">
          <p className="rounded-xl border border-emerald-300/20 bg-emerald-300/8 px-3 py-2 text-sm text-emerald-200">
            {preview.repo} · {preview.ecosystems_available.map((name) => name.toUpperCase()).join(" + ")} · protected {preview.default_branch}</p>
          {preview.ecosystems_available.length > 1 && <label className="block text-sm text-slate-200">Ecosystem
            <select value={settings.ecosystem ?? ""} onChange={(e) => setSettings({ ...settings, ecosystem: (e.target.value || undefined) as Settings["ecosystem"] })}
              className="mt-2 w-full rounded-xl border border-white/15 bg-slate-950 px-3 py-2.5 text-white">
              <option value="">Choose one…</option>
              {preview.ecosystems_available.map((name) => <option key={name} value={name}>{ECOSYSTEM_NAMES[name]}</option>)}</select></label>}
          {settings.ecosystem === "python" && <div><label className="block text-sm text-slate-200">Verify command
            <input value={settings.verify_command ?? ""} onChange={(e) => setSettings({ ...settings, verify_command: e.target.value })}
              aria-describedby="verify-command-help"
              className="mt-2 w-full rounded-xl border border-white/15 bg-slate-950/50 px-3 py-2.5 font-mono text-white outline-none focus:border-violet-300" /></label>
            <p id="verify-command-help" className="mt-1 text-xs text-slate-400">The fleet runs this to check each dependency fix.</p></div>}
          <label className="block text-sm text-slate-200">Upstream GitHub repository (optional)
            <input value={settings.upstream ?? ""} onChange={(e) => setSettings({ ...settings, upstream: e.target.value })}
              placeholder="https://github.com/owner/repo" className="mt-2 w-full rounded-xl border border-white/15 bg-slate-950/50 px-3 py-2.5 text-white outline-none focus:border-violet-300" /></label>
          <div className="grid grid-cols-2 gap-3">
            <label className="text-sm text-slate-200">Security scan
              <select value={settings.security_scan} onChange={(e) => setSettings({ ...settings, security_scan: e.target.value as Settings["security_scan"] })}
                className="mt-2 w-full rounded-xl border border-white/15 bg-slate-950 px-3 py-2.5 text-white"><option value="daily">Daily</option><option value="weekly">Weekly</option></select></label>
            <label className="text-sm text-slate-200">Routine upkeep
              <select value={settings.upkeep_scan} onChange={(e) => setSettings({ ...settings, upkeep_scan: e.target.value as Settings["upkeep_scan"] })}
                className="mt-2 w-full rounded-xl border border-white/15 bg-slate-950 px-3 py-2.5 text-white"><option value="weekly">Weekly</option><option value="monthly">Monthly</option></select></label>
          </div>
          <label className="block text-sm text-slate-200">Maximum new issues per scan (1–20)
            <input type="number" min={1} max={20} value={settings.max_new_issues}
              onChange={(e) => setSettings({ ...settings, max_new_issues: Number(e.target.value) })}
              className="mt-2 w-28 rounded-xl border border-white/15 bg-slate-950 px-3 py-2.5 text-white" /></label>
        </div>}
        {error && <p role="alert" className="mt-4 text-sm text-rose-300">{error}</p>}
        {preview && !preview.enrolled && !settings.ecosystem && <p className="mt-4 text-sm text-amber-200">Choose an ecosystem to propose enrollment.</p>}
        {preview && settings.ecosystem === "python" && !settings.verify_command?.trim() && <p className="mt-4 text-sm text-amber-200">Enter a verify command to propose enrollment.</p>}
        <div className="mt-6 flex justify-end gap-3"><button type="button" onClick={closeAdd} className="rounded-xl px-4 py-2 text-sm text-slate-300 hover:bg-white/5">Cancel</button>
          <button type="submit" disabled={!preview || saving || preview.enrolled || !settings.ecosystem ||
            (settings.ecosystem === "python" && !settings.verify_command?.trim())}
            className="rounded-xl bg-violet-500 px-4 py-2 text-sm font-semibold text-white disabled:opacity-50">{saving ? "Opening PR…" : "Propose enrollment"}</button></div>
      </form>
    </div>}
  </div>;
}
