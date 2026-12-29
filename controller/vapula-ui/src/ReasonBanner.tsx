/** Why a job stopped (vap-xw46): the plain summary the owner reads first, led
 * by its cue ("Needs you"), with the worker's full report behind a closed
 * Details section; the report alone when there is no summary. */
export function ReasonBanner({ reason, summary, cue, route }: { reason: string; summary?: string; cue?: string; route?: string }) {
  return <div data-testid="thread-reason" className="border-b border-amber-400/15 bg-amber-400/8 px-5 py-2 text-sm text-amber-200">
    {route && <p data-testid="stop-route" className="mb-1 font-medium text-sky-200">{route}</p>}
    {summary ? <>
      <p data-testid="thread-summary">{cue && <strong className="font-semibold text-amber-100">{cue}: </strong>}{summary}</p>
      <details className="mt-1">
        <summary className="cursor-pointer text-xs text-amber-200/70 hover:text-amber-100">Details</summary>
        <p className="mt-1 max-h-60 overflow-y-auto whitespace-pre-wrap break-words text-xs text-amber-100/80">{reason}</p>
      </details>
    </> : reason}
  </div>;
}
