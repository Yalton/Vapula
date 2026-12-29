import { useState } from "react";
import { FleetLimits } from "./api";

const field = "mt-1 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-slate-100 outline-none focus:border-violet-300/50";

function names(text: string) {
  return text.split(/[\n,]/).map((name) => name.trim()).filter(Boolean);
}

export function ScannerTrustSettings({ fleet, busy, onSave }: {
  fleet: FleetLimits; busy: boolean; onSave: (updated: FleetLimits) => void;
}) {
  const [skip, setSkip] = useState((fleet.bot_grant_skip ?? []).join("\n"));
  const [overrideSkip, setOverrideSkip] = useState(fleet.bot_grant_skip !== undefined);
  const [orgs, setOrgs] = useState(Object.entries(fleet.org_owners ?? {})
    .map(([org, login]) => `${org} = ${login}`).join("\n"));
  const [error, setError] = useState("");

  const save = () => {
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
    const updated: FleetLimits = { ...fleet };
    if (Object.keys(owners).length) updated.org_owners = owners;
    else delete updated.org_owners;
    if (overrideSkip) updated.bot_grant_skip = names(skip);
    else delete updated.bot_grant_skip;
    onSave(updated);
  };

  return <details className="rounded-2xl border border-white/10">
    <summary className="cursor-pointer px-4 py-3"><span className="font-semibold text-white">Repository owners and bot access</span>
      <span className="mt-0.5 block pl-4 text-xs text-slate-400">Who counts as the owner of an organisation's repositories, and which repositories the fleet's bot is kept out of.</span></summary>
  <section aria-label="Repository owners and bot access" className="space-y-3 px-4 pb-4">
    <p>These take effect on the next repository scan. Put one entry on each line.</p>
    <label className="block text-xs font-medium text-slate-300" htmlFor="org-owners">Organisation owners</label>
    <textarea id="org-owners" className={field} rows={2} value={orgs} onChange={(e) => setOrgs(e.target.value)}
      placeholder="organisation = login" />
    <p className="text-xs text-slate-400">The login named here counts as the owner of every repository in that organisation:
      they can make owner decisions, and forks for those decisions go in the organisation.</p>
    <label className="flex items-center gap-2 text-sm" htmlFor="override-bot-grant-skip">
      <input id="override-bot-grant-skip" type="checkbox" checked={overrideSkip}
        onChange={(e) => setOverrideSkip(e.target.checked)} />Choose the repositories the bot is kept out of myself
    </label>
    {overrideSkip && <>
      <label className="block text-xs font-medium text-slate-300" htmlFor="bot-grant-skip">Repositories the bot is kept out of</label>
      <textarea id="bot-grant-skip" className={field} rows={3} value={skip} onChange={(e) => setSkip(e.target.value)} />
      <p className="text-xs text-amber-300">Only the repositories listed here will be excluded. An empty list excludes none.</p>
    </>}
    {error && <p role="alert" className="text-xs text-rose-300">{error}</p>}
    <button type="button" onClick={save} disabled={busy}
      className="rounded-xl bg-violet-400 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:opacity-50">
      Save repository rules
    </button>
  </section>
  </details>;
}
