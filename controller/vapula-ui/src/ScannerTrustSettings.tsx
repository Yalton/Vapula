import { useState } from "react";
import { FleetLimits } from "./api";

const field = "mt-1 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-slate-100 outline-none focus:border-violet-300/50";

function names(text: string) {
  return text.split(/[\n,]/).map((name) => name.trim()).filter(Boolean);
}

export function ScannerTrustSettings({ fleet, busy, onSave }: {
  fleet: FleetLimits; busy: boolean; onSave: (updated: FleetLimits) => void;
}) {
  const [global, setGlobal] = useState((fleet.trusted_labelers ?? []).join("\n"));
  const [byRepo, setByRepo] = useState(Object.entries(fleet.repo_trusted_labelers ?? {})
    .map(([repo, logins]) => `${repo} = ${logins.join(", ")}`).join("\n"));
  const [skip, setSkip] = useState((fleet.bot_grant_skip ?? []).join("\n"));
  const [overrideSkip, setOverrideSkip] = useState(fleet.bot_grant_skip !== undefined);
  const [orgs, setOrgs] = useState(Object.entries(fleet.org_owners ?? {})
    .map(([org, login]) => `${org} = ${login}`).join("\n"));
  const [error, setError] = useState("");

  const save = () => {
    const entries: Record<string, string[]> = {};
    const seen = new Set<string>();
    for (const line of byRepo.split("\n").map((value) => value.trim()).filter(Boolean)) {
      const equal = line.indexOf("=");
      const repo = line.slice(0, equal).trim();
      if (equal < 0 || !repo || !line.slice(equal + 1).trim()) {
        setError("Use one owner/repo = login1, login2 entry per line.");
        return;
      }
      if (seen.has(repo.toLowerCase())) {
        setError(`${repo} appears more than once.`);
        return;
      }
      seen.add(repo.toLowerCase());
      entries[repo] = names(line.slice(equal + 1));
    }
    const owners: Record<string, string> = {};
    for (const line of orgs.split("\n").map((value) => value.trim()).filter(Boolean)) {
      const equal = line.indexOf("=");
      const org = line.slice(0, equal).trim();
      const login = line.slice(equal + 1).trim();
      if (equal < 0 || !org || !login || names(login).length !== 1) {
        setError("Use one organisation = login entry per line.");
        return;
      }
      if (Object.keys(owners).some((name) => name.toLowerCase() === org.toLowerCase())) {
        setError(`${org} appears more than once.`);
        return;
      }
      owners[org] = login;
    }
    setError("");
    const updated: FleetLimits = { ...fleet, trusted_labelers: names(global), repo_trusted_labelers: entries };
    if (Object.keys(owners).length) updated.org_owners = owners;
    else delete updated.org_owners;
    if (overrideSkip) updated.bot_grant_skip = names(skip);
    else delete updated.bot_grant_skip;
    onSave(updated);
  };

  return <div className="space-y-3 rounded-2xl border border-white/10 p-4">
    <h2 className="font-semibold text-white">Scanner trust rules</h2>
    <p>These take effect on the next scanner run. Each line accepts one login or repository.</p>
    <label className="block text-xs font-medium text-slate-300" htmlFor="trusted-labelers">Trusted labelers</label>
    <textarea id="trusted-labelers" className={field} rows={3} value={global} onChange={(e) => setGlobal(e.target.value)} />
    <label className="block text-xs font-medium text-slate-300" htmlFor="repo-trusted-labelers">Repository labelers</label>
    <textarea id="repo-trusted-labelers" className={field} rows={3} value={byRepo} onChange={(e) => setByRepo(e.target.value)}
      placeholder="owner/repo = login1, login2" />
    <label className="block text-xs font-medium text-slate-300" htmlFor="org-owners">Organisation owners</label>
    <textarea id="org-owners" className={field} rows={2} value={orgs} onChange={(e) => setOrgs(e.target.value)}
      placeholder="organisation = login" />
    <p className="text-xs text-slate-400">The login named here counts as the owner of every repository in that organisation:
      their agent label is trusted, they can make owner decisions, and forks for those decisions go in the organisation.</p>
    <label className="flex items-center gap-2 text-sm" htmlFor="override-bot-grant-skip">
      <input id="override-bot-grant-skip" type="checkbox" checked={overrideSkip}
        onChange={(e) => setOverrideSkip(e.target.checked)} />Override built-in bot grant exclusions
    </label>
    {overrideSkip && <>
      <label className="block text-xs font-medium text-slate-300" htmlFor="bot-grant-skip">Repositories to skip when granting bot access</label>
      <textarea id="bot-grant-skip" className={field} rows={3} value={skip} onChange={(e) => setSkip(e.target.value)} />
      <p className="text-xs text-amber-300">Only the repositories listed here will be excluded. An empty list excludes none.</p>
    </>}
    {error && <p role="alert" className="text-xs text-rose-300">{error}</p>}
    <button type="button" onClick={save} disabled={busy}
      className="rounded-xl bg-violet-400 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:opacity-50">
      Save scanner trust rules
    </button>
  </div>;
}
