import { useState } from "react";
import { OperatorConfigReply, OwnerConfig } from "./api";

const field = "mt-1 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-slate-100 outline-none focus:border-violet-300/50";
const names = (text: string) => text.split("\n").map((value) => value.trim()).filter(Boolean);

export function OwnerConfigSettings({ reply, busy, onSave }: {
  reply: OperatorConfigReply; busy: boolean; onSave: (value: OwnerConfig) => void;
}) {
  const [repos, setRepos] = useState(reply.config.repos.join("\n"));
  const [org, setOrg] = useState(reply.config.new_repo_org);
  const [publicUrl, setPublicUrl] = useState(reply.config.public_url);
  const [origins, setOrigins] = useState(reply.config.mcp_origins.join("\n"));
  const [team, setTeam] = useState<Record<string, string>>(Object.fromEntries(
    Object.entries(reply.config.team).map(([key, value]) => [key, String(value)])));
  const [clientsText, setClientsText] = useState(JSON.stringify(reply.config.api_clients, null, 2));
  const [coordinationText, setCoordinationText] = useState(JSON.stringify(reply.config.coordination, null, 2));
  const [error, setError] = useState("");

  const save = () => {
    const limits: Record<string, number> = {};
    for (const [key, value] of Object.entries(team)) {
      if (!value.trim()) continue;
      const parsed = Number(value);
      if (!Number.isSafeInteger(parsed) || parsed < 1) {
        setError(`${key} must be a positive whole number, or blank for the default.`);
        return;
      }
      limits[key] = parsed;
    }
    let clients: OwnerConfig["api_clients"];
    let coordination: OwnerConfig["coordination"];
    try {
      clients = JSON.parse(clientsText);
      coordination = JSON.parse(coordinationText);
    } catch {
      setError("API clients and coordination must be valid JSON.");
      return;
    }
    if (!Array.isArray(clients) || !coordination || typeof coordination !== "object"
        || !Array.isArray(coordination.principals)) {
      setError("API clients must be a list and coordination must have a principals list.");
      return;
    }
    if ((clients.length < reply.config.api_clients.length
         || coordination.principals.length < reply.config.coordination.principals.length)
        && !window.confirm("Remove the missing API clients or coordination principals after restart?")) return;
    setError("");
    onSave({ repos: names(repos), new_repo_org: org.trim(), public_url: publicUrl.trim(),
      mcp_origins: names(origins), team: limits, api_clients: clients, coordination });
  };

  return <div className="space-y-3 rounded-2xl border border-white/10 p-4">
    <h2 className="font-semibold text-white">Owner access and job policy</h2>
    <p>Source: <code>~/.config/vapula/config.json</code> on the host.</p>
    <p>{reply.pending_restart ? "Saved on the host; restart Vapula to make these values active." :
      "These values are active. Saving a change requires a Vapula restart."}</p>
    <label className="block text-xs font-medium text-slate-300" htmlFor="owner-repos">Repositories offered for jobs</label>
    <textarea id="owner-repos" className={field} rows={3} value={repos} onChange={(e) => setRepos(e.target.value)}
      placeholder="owner/repo, one per line" />
    <label className="block text-xs font-medium text-slate-300" htmlFor="owner-org">Owner for new repositories</label>
    <input id="owner-org" className={field} value={org} onChange={(e) => setOrg(e.target.value)} />
    <label className="block text-xs font-medium text-slate-300" htmlFor="owner-public-url">Public job link URL</label>
    <input id="owner-public-url" className={field} value={publicUrl} onChange={(e) => setPublicUrl(e.target.value)} />
    <label className="block text-xs font-medium text-slate-300" htmlFor="owner-mcp-origins">Allowed MCP browser origins</label>
    <textarea id="owner-mcp-origins" className={field} rows={2} value={origins} onChange={(e) => setOrigins(e.target.value)}
      placeholder="https://host.example, one per line" />
    <details>
      <summary className="cursor-pointer text-sm font-medium">Advanced team job limits</summary>
      <div className="mt-3 grid gap-3 sm:grid-cols-2">
        {Object.entries(reply.team_defaults).map(([key, value]) => <div key={key}>
          <label className="block text-xs font-medium text-slate-300" htmlFor={`owner-team-${key}`}>{key.replaceAll("_", " ")}</label>
          <input id={`owner-team-${key}`} type="number" min={1} className={field} value={team[key] ?? ""}
            onChange={(event) => setTeam({ ...team, [key]: event.target.value })}
            placeholder={value === null ? "No limit" : `Default: ${value}`} />
        </div>)}
      </div>
    </details>
    <details>
      <summary className="cursor-pointer text-sm font-medium">API client access and coordination</summary>
      <div className="mt-3 space-y-3">
        <p className="text-xs text-slate-400">Edit existing client and principal scopes here. Credential hashes and callback secrets are kept on the server and are never shown.</p>
        <label className="block text-xs font-medium text-slate-300" htmlFor="owner-api-clients">API clients (JSON)</label>
        <textarea id="owner-api-clients" className={`${field} font-mono`} rows={8} value={clientsText}
          onChange={(event) => setClientsText(event.target.value)} />
        <label className="block text-xs font-medium text-slate-300" htmlFor="owner-coordination">Coordination (JSON)</label>
        <textarea id="owner-coordination" className={`${field} font-mono`} rows={10} value={coordinationText}
          onChange={(event) => setCoordinationText(event.target.value)} />
      </div>
    </details>
    <p className="text-xs text-slate-400">API clients: {reply.api_clients.length ? reply.api_clients.join(", ") : "none"}.
      Coordination: {reply.coordination_enabled ? "enabled" : "off"}. Password: {reply.password_configured ? "set" : "missing"}.</p>
    {error && <p role="alert" className="text-xs text-rose-300">{error}</p>}
    <button type="button" onClick={save} disabled={busy}
      className="rounded-xl bg-violet-400 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:opacity-50">
      Save owner settings
    </button>
  </div>;
}
