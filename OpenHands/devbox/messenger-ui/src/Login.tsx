import { FormEvent, useState } from "react";
import { ArrowRight, LockKeyhole } from "lucide-react";
import { api } from "./api";

export function Login({ onDone }: { onDone: () => void }) {
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const submit = (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    api.login(password).then(onDone).catch(() => setError("That password didn't work. Try again."))
      .finally(() => setBusy(false));
  };
  return <div className="login-screen min-h-screen text-slate-100">
    <div className="login-glow" aria-hidden="true" />
    <main className="relative mx-auto flex min-h-screen w-full max-w-5xl items-center justify-center px-5 py-12">
      <div className="w-full max-w-md">
        <div className="mb-8 flex items-center gap-3">
          <div className="flex h-11 w-11 items-center justify-center rounded-2xl bg-violet-400/15 text-xl font-bold text-violet-200 ring-1 ring-violet-300/20">✦</div>
          <div><div className="text-lg font-semibold tracking-tight">Fleet Messenger</div>
            <div className="text-xs uppercase tracking-[.2em] text-slate-400">Your agent workspace</div></div>
        </div>
        <form onSubmit={submit} className="rounded-3xl border border-white/10 bg-(--surface-sidebar)/90 p-7 shadow-2xl shadow-black/30 backdrop-blur sm:p-9">
          <div className="mb-7">
            <h1 className="text-3xl font-semibold tracking-tight text-white">Welcome back</h1>
            <p className="mt-2 text-sm leading-6 text-slate-400">Sign in to see your agents and the work they are doing.</p>
          </div>
          <label htmlFor="fleet-password" className="mb-2 block text-sm font-medium text-slate-200">Password</label>
          <div className="flex items-center gap-3 rounded-xl border border-white/10 bg-(--surface-well) px-4 focus-within:border-violet-400/70 focus-within:ring-2 focus-within:ring-violet-400/10">
            <LockKeyhole size={17} className="text-slate-500" aria-hidden="true" />
            <input id="fleet-password" aria-label="Password" type="password" autoComplete="current-password" value={password}
              onChange={(e) => setPassword(e.target.value)} className="h-12 w-full bg-transparent text-white outline-none placeholder:text-slate-600" autoFocus placeholder="Enter your password" />
          </div>
          {error && <p className="mt-3 text-sm text-rose-300" role="alert">{error}</p>}
          <button disabled={busy || !password} className="mt-6 flex h-12 w-full items-center justify-center gap-2 rounded-xl bg-violet-400 font-semibold text-slate-950 transition hover:bg-violet-300 disabled:cursor-not-allowed disabled:opacity-50">
            {busy ? "Signing in…" : "Sign in"}<ArrowRight size={17} aria-hidden="true" />
          </button>
        </form>
        <p className="mt-6 text-center text-xs text-slate-500">Local agents, frontier models, one place to follow the work.</p>
      </div>
    </main>
  </div>;
}
