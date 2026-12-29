import { useState } from "react";
import { api, CredentialChange, CredentialStatus } from "./api";
import { NAMES } from "./OtherConfiguration";

const field = "mt-1 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-slate-100 outline-none focus:border-violet-300/50";
const primary = "rounded-xl bg-violet-400 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:opacity-50";
const quiet = "rounded-xl border border-white/15 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-white/5 disabled:opacity-50";
const danger = "rounded-xl border border-rose-300/40 px-3 py-1.5 text-xs font-medium text-rose-200 hover:bg-rose-500/10 disabled:opacity-50";
const list = (text: string) => text.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);

function State({ ok, children }: { ok: boolean; children: React.ReactNode }) {
  return <span className={`rounded-full px-2 py-0.5 text-xs font-medium ${ok ? "bg-emerald-400/15 text-emerald-200" : "bg-white/8 text-slate-300"}`}>{children}</span>;
}

function Part({ title, state, ok, children }: { title: string; state: string; ok: boolean; children: React.ReactNode }) {
  return <div className="space-y-2 border-t border-white/10 pt-3">
    <div className="flex flex-wrap items-center gap-2"><h3 className="font-medium text-white">{title}</h3><State ok={ok}>{state}</State></div>
    {children}
  </div>;
}

/** Change the owner password, the forge tokens, API client and coordination tokens (owner, 2026-12-13;
 * vap-dqju.7). Each change needs the current password; a new token is shown once; vapulad applies
 * changes when it restarts. The same changes can be made on the host with the vapula command. */
export function CredentialSettings({ status, onStatus }: { status: CredentialStatus; onStatus: (s: CredentialStatus) => void }) {
  const [current, setCurrent] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [again, setAgain] = useState("");
  const [forgeToken, setForgeToken] = useState({ forge: "", owner_forge: "" });
  const [client, setClient] = useState({ name: "", owner: false, repos: "", contacts: "" });
  const [principal, setPrincipal] = useState({ name: "", repos: "", beads_actor: "" });
  const [confirmRevoke, setConfirmRevoke] = useState("");
  const [revealed, setRevealed] = useState<{ what: string; token: string } | null>(null);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const send = async (change: Omit<CredentialChange, "current_password">, what: string, done: () => void) => {
    if (!current) { setError("Type your current password first."); return; }
    setBusy(true); setError(""); setNotice(""); setRevealed(null); setConfirmRevoke("");
    try {
      const reply = await api.credentialChange({ ...change, current_password: current });
      if (reply.token) setRevealed({ what, token: reply.token });
      const after = change.kind === "password" ? "Other logins are signed out; the new password works now."
        : reply.old_token_ended && change.revoke ? "It stopped working now."
        : reply.old_token_ended ? "The old token stopped working now; the new one works after Vapula restarts."
        : "Restart Vapula to apply.";
      setNotice(`${what}${reply.login ? ` (belongs to ${reply.login})` : ""}. ${after}`);
      setCurrent(""); done();
      onStatus(await api.credentialStatus());
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally { setBusy(false); }
  };
  // Revoking or replacing a token stops the old one working after the restart, so both ask twice.
  const revoke = (kind: "api-client" | "coordination", name: string) => confirmRevoke === `revoke:${kind}:${name}`
    ? send({ kind, name, revoke: true }, `Revoked ${name}`, () => {})
    : setConfirmRevoke(`revoke:${kind}:${name}`);
  const rotate = (kind: "api-client" | "coordination", name: string) => confirmRevoke === `rotate:${kind}:${name}`
    ? send({ kind, name }, `New token for ${name}`, () => {})
    : setConfirmRevoke(`rotate:${kind}:${name}`);

  return <details className="rounded-2xl border border-white/10 text-sm text-slate-300">
    <summary className="cursor-pointer px-4 py-3"><span className="font-semibold text-white">{NAMES.credentials}</span>
      <span className="mt-0.5 block pl-4 text-xs text-slate-400">Change the owner password, the forge sign-ins, and which programs and agent sessions may use Vapula.</span></summary>
  <section aria-label={NAMES.credentials} className="space-y-4 px-4 pb-4">
    <p>Passwords and tokens you saved are never shown again. A new token appears once, right after you create it. A new password, or a token you revoke or replace, works at once; a new token works after Vapula restarts.
      This page is not encrypted, so someone on your network could read what you type here; Technical details, below, names the commands that do the same on the host.</p>
    <div>
      <label className="block text-xs font-medium text-slate-200" htmlFor="cred-current">Current password (needed for every change)</label>
      <input id="cred-current" type="password" autoComplete="current-password" className={field} value={current}
        onChange={(e) => setCurrent(e.target.value)} />
    </div>
    {status.pending_restart && !notice && <p className="rounded-xl border border-amber-300/30 bg-amber-400/10 px-3 py-2 text-xs text-amber-100">
      Access changes are saved but not loaded yet; restart Vapula to apply them.</p>}
    {error && <p role="alert" className="rounded-xl border border-rose-300/30 bg-rose-500/10 px-3 py-2 text-rose-200">{error}</p>}
    {notice && <p role="status" className="rounded-xl border border-emerald-300/30 bg-emerald-400/10 px-3 py-2 font-medium text-emerald-100">{notice}</p>}
    {revealed && <div className="space-y-1 rounded-xl border border-amber-300/40 bg-amber-400/10 p-3">
      <p className="text-xs font-semibold text-amber-100">New token for {revealed.what.replace(/^(Created|New token for) /, "")}: copy it now, it is not shown again</p>
      <code data-testid="revealed-token" className="block select-all [overflow-wrap:anywhere] text-xs text-white">{revealed.token}</code>
      <button type="button" className={quiet} onClick={() => { void navigator.clipboard?.writeText(revealed.token); }}>Copy</button>
    </div>}

    <Part title={NAMES.password} state={status.password ? "set" : "not set"} ok={status.password}>
      <div className="grid gap-2 sm:grid-cols-2">
        <label className="text-xs">New password<input type="password" autoComplete="new-password" className={field} value={newPassword} onChange={(e) => setNewPassword(e.target.value)} /></label>
        <label className="text-xs">New password again<input type="password" autoComplete="new-password" className={field} value={again} onChange={(e) => setAgain(e.target.value)} /></label>
      </div>
      <button type="button" className={primary} disabled={busy || !newPassword || newPassword !== again}
        onClick={() => send({ kind: "password", new_password: newPassword }, "Password changed", () => { setNewPassword(""); setAgain(""); })}>Change password</button>
      {newPassword && again && newPassword !== again && <p className="text-xs text-amber-200">The two new passwords differ.</p>}
    </Part>

    {(["forge", "owner_forge"] as const).map((kind) => <Part key={kind} title={kind === "forge" ? NAMES.forge : NAMES.ownerForge}
      state={status[kind].configured ? "set" : "not set"} ok={status[kind].configured}>
      {!status[kind].file ? <p className="text-xs text-slate-400">Not set up on this install. It is turned on through the deploy (Technical details, below, names the setting); then the token is set here.</p>
        : !status.forge_checkable ? <p className="text-xs text-slate-400">Vapula has no forge address to check a new token with.</p>
        : <>
          <label className="block text-xs">New token (checked with the forge before it is saved)
            <input type="password" autoComplete="off" className={field} value={forgeToken[kind]} onChange={(e) => setForgeToken({ ...forgeToken, [kind]: e.target.value })} /></label>
          <button type="button" className={primary} disabled={busy || !forgeToken[kind].trim()}
            onClick={() => send({ kind, token: forgeToken[kind].trim() }, "Forge token replaced", () => setForgeToken({ ...forgeToken, [kind]: "" }))}>Replace token</button>
        </>}
    </Part>)}

    <Part title={NAMES.clients} state={status.api_clients.length ? `${status.api_clients.length}` : "none"} ok={status.api_clients.length > 0}>
      <ul className="space-y-1.5">{status.api_clients.map((c) => <li key={c.name} className="flex flex-wrap items-center gap-2">
        <span className="font-medium text-slate-100">{c.name}</span>
        <span className="text-xs text-slate-400">{c.owner ? "acts as the owner" : "scoped"}{c.from_policy_file ? " · its access is set by the deploy" : ""}</span>
        <span className="ml-auto flex gap-2">
          <button type="button" className={quiet} disabled={busy} onClick={() => rotate("api-client", c.name)}>{confirmRevoke === `rotate:api-client:${c.name}` ? "Confirm: replace token" : "New token"}</button>
          <button type="button" className={danger} disabled={busy} onClick={() => revoke("api-client", c.name)}>{confirmRevoke === `revoke:api-client:${c.name}` ? "Confirm revoke" : "Revoke"}</button>
        </span>
      </li>)}</ul>
      <details className="mt-3 rounded-xl border border-white/10 p-3"><summary className="cursor-pointer text-xs font-medium text-slate-200">Add a program</summary>
        <div className="mt-2 grid gap-2 sm:grid-cols-2">
          <label className="text-xs">Name<input className={field} value={client.name} onChange={(e) => setClient({ ...client, name: e.target.value })} /></label>
          <label className="flex items-end gap-2 text-xs"><input type="checkbox" checked={client.owner} onChange={(e) => setClient({ ...client, owner: e.target.checked })} />Acts as the owner (every repository and agent)</label>
          {!client.owner && <>
            <label className="text-xs">Repositories (owner/name, comma separated)<input className={field} value={client.repos} onChange={(e) => setClient({ ...client, repos: e.target.value })} /></label>
            <label className="text-xs">Agents it may use (comma separated)<input className={field} value={client.contacts} onChange={(e) => setClient({ ...client, contacts: e.target.value })} /></label>
          </>}
        </div>
        <button type="button" className={`${primary} mt-2`} disabled={busy || !client.name}
          onClick={() => send({ kind: "api-client", name: client.name, owner: client.owner, ...(client.owner ? {} : { repos: list(client.repos), contacts: list(client.contacts) }) },
            `Created ${client.name}`, () => setClient({ name: "", owner: false, repos: "", contacts: "" }))}>Add program</button>
      </details>
    </Part>

    <Part title={NAMES.principals} state={status.coordination_principals.length ? `${status.coordination_principals.length}` : "none"} ok={status.coordination_principals.length > 0}>
      <ul className="space-y-1.5">{status.coordination_principals.map((name) => <li key={name} className="flex flex-wrap items-center gap-2">
        <span className="font-medium text-slate-100">{name}</span>
        <span className="ml-auto flex gap-2">
          <button type="button" className={quiet} disabled={busy} onClick={() => rotate("coordination", name)}>{confirmRevoke === `rotate:coordination:${name}` ? "Confirm: replace token" : "New token"}</button>
          <button type="button" className={danger} disabled={busy} onClick={() => revoke("coordination", name)}>{confirmRevoke === `revoke:coordination:${name}` ? "Confirm revoke" : "Revoke"}</button>
        </span>
      </li>)}</ul>
      <details className="mt-3 rounded-xl border border-white/10 p-3"><summary className="cursor-pointer text-xs font-medium text-slate-200">Add an agent session</summary>
        <div className="mt-2 grid gap-2 sm:grid-cols-3">
          <label className="text-xs">Name<input className={field} value={principal.name} onChange={(e) => setPrincipal({ ...principal, name: e.target.value })} /></label>
          <label className="text-xs">Repositories (comma separated)<input className={field} value={principal.repos} onChange={(e) => setPrincipal({ ...principal, repos: e.target.value })} /></label>
          <label className="text-xs">Name in the task tracker (optional)<input className={field} value={principal.beads_actor} onChange={(e) => setPrincipal({ ...principal, beads_actor: e.target.value })} /></label>
        </div>
        <button type="button" className={`${primary} mt-2`} disabled={busy || !principal.name || !principal.repos.trim()}
          onClick={() => send({ kind: "coordination", name: principal.name, repos: list(principal.repos), beads_actor: principal.beads_actor || undefined },
            `Created ${principal.name}`, () => setPrincipal({ name: "", repos: "", beads_actor: "" }))}>Add session</button>
      </details>
    </Part>
  </section>
  </details>;
}
