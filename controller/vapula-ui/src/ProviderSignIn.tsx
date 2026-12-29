import { useEffect, useRef, useState } from "react";
import { CheckCircle2, Copy, ExternalLink, Loader2, LogIn, X } from "lucide-react";
import { api, isAuthLost, ProviderSignIn, SignIn } from "./api";
import { clockTime } from "./time";

const primary = "inline-flex items-center gap-1.5 rounded-xl bg-violet-400 px-3 py-2 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:cursor-not-allowed disabled:bg-violet-400/25 disabled:text-violet-100 disabled:hover:bg-violet-400/25";
const quiet = "inline-flex items-center gap-1.5 rounded-xl border border-white/15 px-3 py-2 text-xs font-medium text-slate-200 hover:bg-white/5 disabled:opacity-50";
const field = "w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-slate-100 outline-none placeholder:text-slate-500 focus:border-violet-300/50";
const finished = (s: SignIn["state"]) => s === "done" || s === "failed" || s === "expired" || s === "cancelled";

/** Who a sign-in affects, said before the owner starts one. */
const affects = (row: ProviderSignIn) => row.agents.length
  ? `This signs ${row.label} in for the whole fleet: ${row.agents.join(", ")}.`
  : `This signs ${row.label} in for the whole fleet.`;

/** Sign a provider in again from the page (vap-c4f8): the provider's own sign-in page opens in a new
 * tab, the page shows any one-time code, takes back the code the sign-in page shows, then says whether
 * it worked. The new sign-in replaces the old one only once it works. */
export function SignInAgain({ row, onDone, onLive, onAuthLost, showAffects = false }: {
  row: ProviderSignIn; onDone: () => void; onLive?: (live: boolean) => void; onAuthLost: () => void;
  /** Say who the sign-in affects (on an agent's page; the Providers tab lists them already). */
  showAffects?: boolean }) {
  const [attempt, setAttempt] = useState<SignIn | null>(null);
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [copied, setCopied] = useState(false);
  const told = useRef("");
  const fail = (err: unknown) => {
    if (isAuthLost(err)) { onAuthLost(); return; }
    setError(err instanceof Error ? err.message : String(err));
  };
  const live = attempt !== null && !finished(attempt.state);
  useEffect(() => { onLive?.(live); }, [live]); // eslint-disable-line react-hooks/exhaustive-deps

  // Poll a running attempt; tell the page once when it is done.
  useEffect(() => {
    if (!attempt || finished(attempt.state)) {
      if (attempt?.state === "done" && told.current !== attempt.id) { told.current = attempt.id; onDone(); }
      return;
    }
    const timer = window.setTimeout(() => api.signInStatus(attempt.id).then(setAttempt).catch(fail), 1500);
    return () => window.clearTimeout(timer);
  }, [attempt]); // eslint-disable-line react-hooks/exhaustive-deps

  const act = async (run: () => Promise<SignIn>) => {
    setBusy(true); setError("");
    try { setAttempt(await run()); } catch (err) { fail(err); } finally { setBusy(false); }
  };
  const start = () => { setCode(""); setCopied(false); act(() => api.signInStart(row.provider)); };
  const copy = () => { if (attempt?.device_code) navigator.clipboard?.writeText(attempt.device_code).then(() => setCopied(true)).catch(() => {}); };
  const retryLabel = attempt?.state === "failed" || attempt?.state === "expired" ? "Start again" : "Sign in again";
  // While the owner works on the vendor's page, the numbered steps say what to do; the broker's
  // message is shown when the attempt starts, is checked or has ended.
  const showMessage = attempt !== null && (finished(attempt.state) || attempt.state === "starting" || attempt.state === "checking");
  const until = attempt && !Number.isNaN(Date.parse(attempt.expires_at)) ? clockTime(Date.parse(attempt.expires_at)) : "";

  return <div className="space-y-3" data-testid={`sign-in-${row.provider}`}>
    {showMessage && <div role="status" aria-live="polite"
      className={`rounded-xl border px-3 py-2 text-sm ${attempt.state === "done" ? "border-emerald-300/30 bg-emerald-400/10 text-emerald-100"
        : finished(attempt.state) && attempt.state !== "cancelled" ? "border-amber-300/30 bg-amber-300/10 text-amber-100"
        : "border-white/10 bg-white/[0.03] text-slate-200"}`}>
      {attempt.state === "done" ? <CheckCircle2 size={15} className="mr-1.5 inline align-[-3px]" aria-hidden="true" />
        : !finished(attempt.state) && <Loader2 size={15} className="mr-1.5 inline animate-spin align-[-3px]" aria-hidden="true" />}
      {attempt.message}</div>}
    {live && attempt.state !== "starting" && <ol className="list-decimal space-y-3 pl-5 text-sm text-slate-200">
      {attempt.link && <li>
        <a className="font-medium text-violet-200 underline underline-offset-2 hover:text-violet-100" href={attempt.link}
          target="_blank" rel="noreferrer noopener">Open the {row.label} sign-in page<ExternalLink size={13} className="ml-1 inline align-[-2px]" aria-hidden="true" /></a>
        <span className="text-slate-300"> (a new tab) and sign in with the account the fleet should use.</span></li>}
      {attempt.device_code && <li>
        <span>Enter this code on that page:</span>
        <div className="mt-1 flex flex-wrap items-center gap-2">
          <span className="select-all rounded-lg border border-white/25 bg-black/40 px-3 py-1.5 font-mono text-lg tracking-widest text-white"
            data-testid="device-code">{attempt.device_code}</span>
          <button type="button" className={quiet} onClick={copy}><Copy size={13} aria-hidden="true" />{copied ? "Copied" : "Copy code"}</button>
        </div></li>}
      {attempt.needs_code && <li>
        <label htmlFor={`sign-in-code-${row.provider}`}>{attempt.code_hint || "Paste the code the sign-in page shows:"}</label>
        <form className="mt-1 flex flex-wrap gap-2" onSubmit={(e) => { e.preventDefault(); act(() => api.signInCode(attempt.id, code)); }}>
          <input id={`sign-in-code-${row.provider}`} className={`${field} min-w-0 flex-1 basis-48`} value={code} autoComplete="off" spellCheck={false}
            placeholder={attempt.code_hint ? "Code or full address" : "Paste the code here"} onChange={(e) => setCode(e.target.value)} disabled={attempt.state !== "waiting"} />
          <button type="submit" className={primary} disabled={busy || attempt.state !== "waiting" || code.trim() === ""}>
            {attempt.state === "checking" ? "Checking…" : "Finish sign-in"}</button>
        </form></li>}
      {!attempt.needs_code && attempt.state === "waiting" && <li className="list-none -ml-5 text-slate-400">
        <Loader2 size={14} className="mr-1.5 inline animate-spin align-[-2px]" aria-hidden="true" />
        Waiting for you to finish on the sign-in page. This page notices by itself.</li>}
    </ol>}
    {live && <div className="flex flex-wrap items-center gap-3">
      <button type="button" className={quiet} onClick={() => act(() => api.signInCancel(attempt.id))} disabled={busy}>
        <X size={14} aria-hidden="true" />Cancel</button>
      {until && <span className="text-xs text-slate-300">The old sign-in stays until this one works. This attempt stops at {until}.</span>}
    </div>}
    {!live && <div className="space-y-1.5">
      {showAffects && attempt?.state !== "done" && <p className="text-sm text-slate-300">{affects(row)}</p>}
      <button type="button" className={row.signed_out || attempt?.state === "failed" || attempt?.state === "expired" ? primary : quiet}
        onClick={start} disabled={busy}>
        <LogIn size={14} aria-hidden="true" />{busy ? "Starting…" : retryLabel}</button>
    </div>}
    {error && <p role="alert" className="text-sm text-rose-300">{error}</p>}
  </div>;
}

const stateText = (row: ProviderSignIn, live: boolean) => live ? "Signing in again" : row.signed_out ? "Sign-in expired"
  : row.state === "ok" ? "Signed in" : row.state === "unknown" ? "State not known" : row.state === "usage_limit" ? "Out of usage" : "Not working";

const names = (list: string[]) => list.length < 2 ? list.join("") : `${list.slice(0, -1).join(", ")} and ${list[list.length - 1]}`;
const possessive = (list: string[]) => list.length === 1 ? `${list[0]}'s` : `${names(list)}'s`;

/** Which agents wait for the sign-in and which use another provider meanwhile. */
function waitText(row: ProviderSignIn) {
  const waiting = row.waiting ?? [], switching = row.switching ?? [];
  const parts = [];
  if (waiting.length) parts.push(`${possessive(waiting)} jobs wait until you sign in again.`);
  if (switching.length) parts.push(`${names(switching)} ${switching.length === 1 ? "uses" : "use"} another provider meanwhile.`);
  return parts.length ? ` ${parts.join(" ")}` : "";
}

function ProviderCard({ row, onChanged, onAuthLost }: { row: ProviderSignIn; onChanged: () => void; onAuthLost: () => void }) {
  const [live, setLive] = useState(false);
  return <div className="space-y-3 rounded-2xl border border-white/10 bg-white/[0.02] p-4">
    <div className="flex flex-wrap items-center gap-2">
      <h3 className="font-medium text-white">{row.label}</h3>
      <span data-testid={`sign-in-state-${row.provider}`} className={`rounded-full px-2 py-0.5 text-xs font-medium ${live ? "bg-violet-400/15 text-violet-100"
        : row.signed_out ? "bg-amber-300/15 text-amber-200" : row.state === "ok" ? "bg-emerald-400/15 text-emerald-200" : "bg-white/8 text-slate-300"}`}>
        {stateText(row, live)}</span>
    </div>
    <p className="text-sm text-slate-300">{row.agents.length ? `Used by ${row.agents.join(", ")}.` : "No agent uses it now."}
      {row.signed_out && waitText(row)}</p>
    {row.can_sign_in ? <SignInAgain row={row} onDone={onChanged} onLive={setLive} onAuthLost={onAuthLost} />
      : <p className="rounded-xl border border-white/10 bg-white/[0.03] px-3 py-2 text-sm text-slate-300">{row.steps}</p>}
  </div>;
}

/** Settings → Providers: every provider an agent uses, its sign-in state, and the way to sign it in. */
export function ProviderSignIns({ rows, onChanged, onAuthLost }: { rows: ProviderSignIn[] | null; onChanged: () => void; onAuthLost: () => void }) {
  if (rows === null) return <p role="status" className="p-5 text-sm text-slate-400">Loading providers…</p>;
  return <section id="provider-sign-ins" aria-label="Provider sign-ins" className="max-w-2xl space-y-4 p-5">
    <p className="text-sm text-slate-300">Signing a provider in again replaces its old sign-in only once the new one works.</p>
    {rows.length === 0 && <p className="text-sm text-slate-400">No agent uses a frontier provider.</p>}
    {rows.map((row) => <ProviderCard key={row.provider} row={row} onChanged={onChanged} onAuthLost={onAuthLost} />)}
  </section>;
}

/** The plain notice an agent's settings show in place of a model-list error when its provider is
 * signed out. */
export function SignedOutNotice({ row, agent, onDone, onAuthLost }: { row: ProviderSignIn; agent: string; onDone: () => void; onAuthLost: () => void }) {
  return <div className="mt-2 space-y-2 rounded-xl border border-amber-300/25 bg-amber-300/8 p-3" data-testid={`signed-out-${row.provider}`}>
    <p className="text-sm text-amber-100">The {row.label} sign-in has expired, so {agent || "this agent"} cannot use {row.label} until it is signed in again.</p>
    {row.can_sign_in ? <SignInAgain row={row} onDone={onDone} onAuthLost={onAuthLost} showAffects />
      : <p className="text-sm text-slate-300">{row.steps}</p>}
  </div>;
}
