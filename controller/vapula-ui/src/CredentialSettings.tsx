import { CredentialStatus } from "./api";

/** One secret: whether it is set, and the command that changes it on the Vapula host. */
function Secret({ name, state, ok, command }: { name: string; state: string; ok: boolean; command: string }) {
  return <li className="space-y-1 border-t border-white/10 pt-3">
    <div className="flex flex-wrap items-baseline gap-x-2">
      <span className="font-medium text-white">{name}</span>
      <span className={`rounded-full px-2 py-0.5 text-xs font-medium ${ok ? "bg-emerald-400/15 text-emerald-200" : "bg-white/8 text-slate-300"}`}>{state}</span>
    </div>
    <code className="block whitespace-pre-wrap [overflow-wrap:anywhere] rounded-lg bg-black/30 px-3 py-2 text-xs text-slate-200">{command}</code>
  </li>;
}

/** Which secrets are set, read-only. They are changed on the host from the command line, never here,
 * because this page is plain HTTP on the LAN (owner decision; vap-dqju.7). */
export function CredentialSettings({ status }: { status: CredentialStatus }) {
  const names = (list: string[], none: string) => list.length ? list.join(", ") : none;
  return <section aria-label="Credentials" className="space-y-3 rounded-2xl border border-white/10 p-4 text-sm text-slate-300">
    <h2 className="font-semibold text-white">Credentials</h2>
    <p>Secrets are never shown or changed on this page, which travels unencrypted over your network.
      Change them on the Vapula host with the commands below, then restart <code>vapula.service</code>.
      A new token is printed once. <code>vapula</code> is in the install&apos;s <code>bin</code> directory.</p>
    <ul className="space-y-3">
      <Secret name="Owner password" state={status.password ? "set" : "not set"} ok={status.password} command="vapula password" />
      <Secret name="Fleet forge token" state={status.forge.configured ? "set" : "not set"} ok={status.forge.configured}
        command={`vapula forge-token --file ${status.forge.file || "PATH   # the file in vapulad's VAPULA_FORGE_TOKEN_FILE"}`} />
      <Secret name="Owner forge token" state={status.owner_forge.configured ? "set" : "not set"} ok={status.owner_forge.configured}
        command={`vapula forge-token --file ${status.owner_forge.file || "PATH   # the file in vapulad's VAPULA_OWNER_FORGE_TOKEN_FILE"}`} />
      <Secret name="API clients" state={names(status.api_clients, "none")} ok={status.api_clients.length > 0}
        command={"vapula client-token NAME --repo owner/name [--contact AGENT]\nvapula client-token NAME --revoke"} />
      <Secret name="Coordination principals" state={names(status.coordination_principals, "none")} ok={status.coordination_principals.length > 0}
        command={"vapula coord-principal NAME --repo owner/name\nvapula coord-principal NAME --revoke"} />
    </ul>
  </section>;
}
