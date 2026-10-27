import { useState } from "react";
import { api, CredentialReply, CredentialStatus, OperatorConfigReply } from "./api";

const field = "mt-1 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-slate-100 outline-none focus:border-violet-300/50";
const button = "rounded-xl bg-violet-400 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:opacity-50";

export function CredentialSettings({ owner, status, onSettings, onStatus, onError }: {
  owner: OperatorConfigReply; status: CredentialStatus;
  onSettings: (settings: OperatorConfigReply) => void;
  onStatus: (status: CredentialStatus) => void; onError: (error: unknown) => void;
}) {
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [giteaKind, setGiteaKind] = useState<"fleet" | "vapula">("fleet");
  const [giteaToken, setGiteaToken] = useState("");
  const [clientSpec, setClientSpec] = useState('{"name":"new-client","contacts":[],"repos":[]}');
  const [principalSpec, setPrincipalSpec] = useState('{"id":"new-agent","repos":[],"scopes":["register","discover"]}');
  const [rotateCallbackSecret, setRotateCallbackSecret] = useState(false);
  const [revealed, setRevealed] = useState<CredentialReply | null>(null);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const send = async (action: Record<string, unknown>, message: string) => {
    setBusy(true); setError(""); setNotice(""); setRevealed(null);
    try {
      const reply = await api.credentialAction(action);
      if (reply.settings) onSettings(reply.settings);
      if (action.kind === "fleet" || action.kind === "vapula") onStatus(await api.credentialStatus());
      setRevealed(reply.token || reply.callback_secret ? reply : null);
      setNotice(message);
      setCurrentPassword(""); setNewPassword(""); setGiteaToken("");
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
      onError(caught);
    } finally { setBusy(false); }
  };

  const mint = (kind: "api-client" | "coordination", text: string) => {
    let spec: unknown;
    try { spec = JSON.parse(text); } catch { setError("Credential access fields must be valid JSON."); return; }
    void send({ kind, version: owner.version, spec,
      ...(kind === "api-client" ? { rotate_secret: rotateCallbackSecret } : {}) },
    `${kind === "api-client" ? "API client" : "Coordination principal"} token created; copy it now, then restart Vapula`);
  };

  if (!status.editable) return <div className="rounded-2xl border border-white/10 p-4 text-sm text-amber-300">
    Credential changes require the HTTPS proxy or loopback-only browser mode. Open Settings through that connection to rotate secrets.
  </div>;

  return <div className="space-y-4 rounded-2xl border border-white/10 p-4 text-sm text-slate-300">
    <h2 className="font-semibold text-white">Credentials</h2>
    <p>Stored secrets are never shown here. New API tokens and callback secrets are shown once after creation.</p>
    <div className="space-y-2 border-t border-white/10 pt-3">
      <h3 className="font-medium text-white">Owner password</h3>
      <label className="block text-xs" htmlFor="current-owner-password">Current password</label>
      <input id="current-owner-password" type="password" autoComplete="current-password" className={field}
        value={currentPassword} onChange={(event) => setCurrentPassword(event.target.value)} />
      <label className="block text-xs" htmlFor="new-owner-password">New password</label>
      <input id="new-owner-password" type="password" autoComplete="new-password" className={field}
        value={newPassword} onChange={(event) => setNewPassword(event.target.value)} />
      <button className={button} disabled={busy || !currentPassword || !newPassword}
        onClick={() => void send({ kind: "password", version: owner.version, current_password: currentPassword,
          new_password: newPassword }, "Password saved; restart Vapula to apply")}>Change password</button>
    </div>
    <div className="space-y-2 border-t border-white/10 pt-3">
      <h3 className="font-medium text-white">Gitea tokens</h3>
      <label className="block text-xs" htmlFor="gitea-token-kind">Token used by</label>
      <select id="gitea-token-kind" className={field} value={giteaKind}
        onChange={(event) => setGiteaKind(event.target.value as "fleet" | "vapula")}>
        <option value="fleet">Scanner and watchdog</option><option value="vapula">Vapula jobs</option>
      </select>
      <label className="block text-xs" htmlFor="new-gitea-token">New Gitea token</label>
      <input id="new-gitea-token" type="password" autoComplete="off" className={field}
        value={giteaToken} onChange={(event) => setGiteaToken(event.target.value)} />
      <button className={button} disabled={busy || !giteaToken || !status.gitea[giteaKind]?.configured}
        onClick={() => void send({ kind: giteaKind, version: status.gitea[giteaKind]?.version,
          token: giteaToken }, "Gitea token saved; restart the affected service to apply")}>Rotate Gitea token</button>
    </div>
    <details className="border-t border-white/10 pt-3">
      <summary className="cursor-pointer font-medium text-white">API client token</summary>
      <p className="mt-2 text-xs">Enter a new client with contacts and repository access, or an existing client name to rotate its token.</p>
      <label className="mt-2 block text-xs" htmlFor="client-token-spec">Client access (JSON)</label>
      <textarea id="client-token-spec" className={`${field} font-mono`} rows={4} value={clientSpec}
        onChange={(event) => setClientSpec(event.target.value)} />
      <label className="mt-2 flex items-center gap-2 text-xs">
        <input type="checkbox" checked={rotateCallbackSecret} onChange={(event) => setRotateCallbackSecret(event.target.checked)} />
        Rotate callback signing secret too
      </label>
      <button className={`${button} mt-2`} disabled={busy} onClick={() => mint("api-client", clientSpec)}>Create or rotate API token</button>
    </details>
    <details className="border-t border-white/10 pt-3">
      <summary className="cursor-pointer font-medium text-white">Coordination principal token</summary>
      <label className="mt-2 block text-xs" htmlFor="principal-token-spec">Principal access (JSON)</label>
      <textarea id="principal-token-spec" className={`${field} font-mono`} rows={4} value={principalSpec}
        onChange={(event) => setPrincipalSpec(event.target.value)} />
      <button className={`${button} mt-2`} disabled={busy} onClick={() => mint("coordination", principalSpec)}>Create or rotate coordination token</button>
    </details>
    {error && <p role="alert" className="text-rose-300">{error}</p>}
    {notice && <p role="status" className="text-emerald-300">{notice}</p>}
    {revealed?.token && <p className="break-all rounded-xl border border-amber-300/20 p-3 text-amber-200">New token (shown once): <code>{revealed.token}</code></p>}
    {revealed?.callback_secret && <p className="break-all rounded-xl border border-amber-300/20 p-3 text-amber-200">Callback secret (shown once): <code>{revealed.callback_secret}</code></p>}
  </div>;
}
