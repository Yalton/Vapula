import { useEffect, useRef, useState } from "react";
import { ArrowUpRight, Bell, X } from "lucide-react";
import { Alert, api, isAuthLost } from "./api";

const POLL_MS = 15000;

function when(iso: string) {
  const at = Date.parse(iso);
  return Number.isNaN(at) ? iso : new Date(at).toLocaleString();
}

/** Controller alerts (scanner and watchdog) as a bell in the agent rail, with an expandable list. */
export function Alerts({ onOpenThread, onAuthLost }:
  { onOpenThread: (contact: string, thread: string) => void; onAuthLost: () => void }) {
  const [alerts, setAlerts] = useState<Alert[]>([]);
  const [open, setOpen] = useState(false);
  const [error, setError] = useState("");
  const panelRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);

  const fail = (err: Error) => { if (isAuthLost(err)) onAuthLost(); else setError(err.message); };
  const load = () => api.alerts().then((list) => { setAlerts(list); setError(""); }).catch(fail);
  useEffect(() => {
    load();
    const t = setInterval(load, POLL_MS);
    return () => clearInterval(t);
  }, []);
  useEffect(() => {
    if (!open) return;
    panelRef.current?.focus();
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") { setOpen(false); buttonRef.current?.focus(); } };
    const onClick = (e: MouseEvent) => {
      const target = e.target as Node;
      if (!panelRef.current?.contains(target) && !buttonRef.current?.contains(target)) setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("mousedown", onClick);
    return () => { document.removeEventListener("keydown", onKey); document.removeEventListener("mousedown", onClick); };
  }, [open]);

  const dismiss = (alert: Alert) => {
    setAlerts((prev) => prev.filter((a) => a !== alert));
    api.dismissAlert(alert).catch((err) => { if (err.message !== "no such alert") fail(err); }).finally(load);
  };
  const clear = () => {
    setAlerts([]);
    api.dismissAllAlerts().catch(fail).finally(load);
  };

  const count = alerts.length;
  const label = count ? `Controller alerts, ${count} unread` : "Controller alerts";
  return <div className="relative mb-6 px-1 max-lg:px-0">
    <button ref={buttonRef} onClick={() => setOpen((v) => !v)} aria-label={label} title={label} aria-expanded={open}
      className={`flex w-full items-center gap-3 rounded-2xl px-2.5 py-2 text-left text-sm transition max-lg:justify-center max-lg:px-1.5 ${count ? "text-rose-100 hover:bg-rose-300/8" : "text-slate-400 hover:bg-white/5"} ${open ? "bg-white/5" : ""}`}>
      <span className="relative flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-white/5 ring-1 ring-white/8">
        <Bell size={16} aria-hidden="true" />
        {count > 0 && <span data-testid="alert-count" className="absolute -right-1.5 -top-1.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-rose-400 px-1 text-[10px] font-bold leading-none text-slate-950">{count}</span>}
      </span>
      <span className="min-w-0 truncate max-lg:hidden">{count ? `${count} alert${count === 1 ? "" : "s"}` : "No alerts"}</span>
    </button>
    {open && <div ref={panelRef} role="dialog" aria-label="Controller alerts" tabIndex={-1}
      className="absolute left-full top-0 z-30 ml-3 flex max-h-[min(32rem,calc(100dvh-6rem))] w-[min(24rem,calc(100vw-6rem))] flex-col overflow-hidden rounded-3xl border border-white/10 bg-(--surface-dialog) text-slate-100 shadow-2xl shadow-black/50 outline-none max-lg:ml-2">
      <div className="flex items-center justify-between gap-3 border-b border-white/8 px-5 py-4">
        <div><div className="text-xs uppercase tracking-[.15em] text-violet-300">Fleet controller</div>
          <h2 className="mt-0.5 text-base font-semibold">Alerts</h2></div>
        <div className="flex items-center gap-1">
          {count > 0 && <button onClick={clear} className="rounded-lg px-2.5 py-1.5 text-xs text-slate-300 hover:bg-white/5 hover:text-white">Clear all</button>}
          <button onClick={() => { setOpen(false); buttonRef.current?.focus(); }} aria-label="Close alerts" className="rounded-lg p-2 text-slate-400 hover:bg-white/5 hover:text-white"><X size={16} /></button>
        </div>
      </div>
      {error && <p className="px-5 py-2 text-xs text-rose-300" role="alert">Could not load alerts: {error}</p>}
      <ul className="min-h-0 flex-1 space-y-2 overflow-y-auto p-3">
        {alerts.map((alert) => <li key={`${alert.first}|${alert.text}`} data-testid="alert" className="group rounded-2xl border border-rose-300/15 bg-rose-300/[.06] px-4 py-3">
          <div className="flex items-start gap-3">
            <div className="min-w-0 flex-1">
              <div className="text-[11px] text-slate-400">{when(alert.time)}
                {alert.count > 1 && <span data-testid="alert-repeats"> · {alert.count} times since {when(alert.first)}</span>}</div>
              <p className="mt-1 break-words text-sm leading-5 text-slate-100">{alert.text}</p>
              {alert.thread && alert.contact ? <button onClick={() => { setOpen(false); onOpenThread(alert.contact!, alert.thread!); }}
                className="mt-2 inline-flex items-center gap-1 rounded-lg text-xs font-medium text-violet-200 hover:text-violet-100"><span>Open {alertSubject(alert)}</span><ArrowUpRight size={13} /></button>
                : alert.repo && <div className="mt-2 text-xs text-slate-500">{alertSubject(alert)}</div>}
            </div>
            <button onClick={() => dismiss(alert)} aria-label="Dismiss alert" title="Dismiss"
              className="-mr-1 -mt-1 shrink-0 rounded-lg p-1.5 text-slate-500 hover:bg-white/5 hover:text-white"><X size={15} /></button>
          </div>
        </li>)}
        {count === 0 && <li className="px-4 py-8 text-center text-sm text-slate-500">All quiet. The scanner and watchdog have nothing to report.</li>}
      </ul>
    </div>}
  </div>;
}

// What an alert is about: the job's title when it names a job, else its
// repository (and the issue, for alerts from before jobs were named).
function alertSubject(alert: Alert): string {
  if (alert.job) return alert.job;
  return alert.issue != null ? `${alert.repo}#${alert.issue}` : alert.repo ?? "";
}
