/** Why a job stopped (vap-xw46): the plain summary the owner reads first, led
 * by its cue ("Needs you"), with the worker's full report behind a closed
 * Details section; the report alone when there is no summary. */
export function ReasonBanner({ reason, summary, cue, route }: { reason: string; summary?: string; cue?: string; route?: string }) {
  if (route) {
    // An agent or the job's sender has it (vap-wulp): a calm note that asks
    // nothing of the owner, with the worker's report behind Details.
    return <div data-testid="thread-reason" className="border-b border-l-4 border-white/8 border-l-sky-500 bg-(--surface-panel) px-5 py-2 text-sm text-slate-300">
      <p data-testid="stop-route"><strong className="font-semibold text-slate-100">No action needed. </strong>{route}</p>
      <details className="mt-1">
        <summary className="cursor-pointer text-xs text-slate-300 hover:text-slate-100">Why it stopped: the job's report</summary>
        <p className="mt-1 max-h-60 overflow-y-auto whitespace-pre-wrap break-words text-xs text-slate-300">{reason}</p>
      </details>
    </div>;
  }
  return <div data-testid="thread-reason" className="border-b border-amber-400/15 bg-amber-400/8 px-5 py-2 text-sm text-amber-200">
    {summary ? <>
      <p data-testid="thread-summary">{cue && <strong className="font-semibold text-amber-100">{cue}: </strong>}{summary}</p>
      <details className="mt-1">
        <summary className="cursor-pointer text-xs text-amber-200/70 hover:text-amber-100">Details</summary>
        <p className="mt-1 max-h-60 overflow-y-auto whitespace-pre-wrap break-words text-xs text-amber-100/80">{reason}</p>
      </details>
    </> : reason}
  </div>;
}
