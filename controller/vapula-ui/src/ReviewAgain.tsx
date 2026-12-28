import { ScanSearch } from "lucide-react";
import { useState } from "react";
import { api, isAuthLost, type Thread } from "./api";

// ReviewAgain reruns only the review of the job's open PR, as it stands
// (vap-iu4c); Retry beside it reruns the whole job. The job page offers it
// only for a job whose review did not finish (thread.review_again).
export function ReviewAgain({ thread, onDone, onError, onAuthLost }: {
  thread: Thread; onDone: (t: Thread) => void; onError: (message: string) => void; onAuthLost: () => void;
}) {
  const [busy, setBusy] = useState(false);
  if (thread.released_branch || !thread.review_again) return null;
  const run = () => {
    setBusy(true);
    onError("");
    api.reviewAgain(thread.id)
      .then(() => api.thread(thread.id))
      .then(onDone)
      .catch((err) => { if (isAuthLost(err)) onAuthLost(); else onError(err.message); })
      .finally(() => setBusy(false));
  };
  return <button onClick={run} disabled={busy} aria-label="Review again"
    title="Review the pull request again as it stands, without running the job again"
    className="inline-flex items-center gap-1.5 rounded-xl border border-white/10 px-3 py-2 text-xs text-slate-200 hover:bg-white/5 disabled:opacity-50 max-sm:px-2.5">
    <ScanSearch size={14} /><span className="max-sm:hidden">{busy ? "Working…" : "Review again"}</span></button>;
}
