import { ApiClientAccess, OperatorConfigReply } from "./api";

const MAY: [keyof ApiClientAccess, string][] = [["may_submit_jobs", "submit jobs"], ["may_create_repo", "create repositories"],
  ["may_hand_off_projects", "hand off projects"], ["may_run_compute", "run compute"], ["may_manage_compute", "manage compute"],
  ["may_write_beads", "write beads"]];

const list = (values: string[], none: string) => values.length ? values.join(", ") : none;

/** The access part of config.json, read-only: it is edited on the host and read when Vapula starts. */
export function OwnerConfigSettings({ reply }: { reply: OperatorConfigReply }) {
  const { api_clients: clients, coordination } = reply.config;
  return <div className="space-y-3 rounded-2xl border border-white/10 p-4">
    <h2 className="font-semibold text-white">Owner access</h2>
    <p>Source: <code>{reply.source || "~/.config/vapula/config.json"}</code> on the host, read when Vapula starts. To change it, edit the file and restart Vapula. Token hashes and the password are never shown.</p>
    <h3 className="text-sm font-medium text-white">API clients</h3>
    {clients.length ? <ul aria-label="API clients" className="space-y-2 text-xs">{clients.map((c) => <li key={c.name}
      className="rounded-xl border border-white/8 px-3 py-2">
      <span className="font-semibold text-slate-100">{c.name}</span>
      {c.owner ? <span className="ml-2 text-slate-400">acts as the owner</span> : <span className="block text-slate-400">
        Agents: {list(c.contacts, "any")} · Repositories: {list(c.repos, "none")} · May: {list(MAY.filter(([key]) => c[key]).map(([, text]) => text), "nothing")}
        {c.max_open_jobs ? ` · Up to ${c.max_open_jobs} open jobs` : ""}</span>}
    </li>)}</ul> : <p className="text-xs text-slate-400">None.</p>}
    <h3 className="text-sm font-medium text-white">Coordination</h3>
    <p className="text-xs text-slate-400">{coordination.enabled ? "Enabled." : "Off."}</p>
    {coordination.principals.length > 0 && <ul aria-label="Coordination principals" className="space-y-2 text-xs">
      {coordination.principals.map((p) => <li key={p.id} className="rounded-xl border border-white/8 px-3 py-2">
        <span className="font-semibold text-slate-100">{p.id}</span>
        <span className="block text-slate-400">Scopes: {list(p.scopes, "none")} · Repositories: {list(p.repos, "any")}{p.beads_actor ? ` · Beads as ${p.beads_actor}` : ""}</span>
      </li>)}</ul>}
    <p className="text-xs text-slate-400">Password: {reply.password_configured ? "set" : "missing"}.</p>
  </div>;
}
