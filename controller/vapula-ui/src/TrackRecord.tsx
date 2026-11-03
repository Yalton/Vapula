import { useEffect, useState } from "react";
import { api, TrackRecord, TrackRecordGroup } from "./api";

const percent = (rate: number | null) => rate === null ? "–" : `${Math.round(rate * 100)}%`;

function duration(seconds: number | null) {
  if (seconds === null) return "–";
  if (seconds < 3600) return `${Math.max(1, Math.round(seconds / 60))} min`;
  if (seconds < 172800) return `${Math.round(seconds / 360) / 10} h`;
  return `${Math.round(seconds / 86400)} d`;
}

const COLUMNS: [string, (g: TrackRecordGroup) => string | number][] = [
  ["Pull requests", (g) => g.total],
  ["Merged unchanged", (g) => g.merged_unchanged],
  ["Owner commits", (g) => g.merged_owner_commits],
  ["Changes requested", (g) => g.changes_requested],
  ["Closed unmerged", (g) => g.closed_unmerged],
  ["Withdrawn", (g) => g.withdrawn],
  ["Unchanged rate", (g) => percent(g.unchanged_rate)],
  ["With evidence", (g) => percent(g.evidence_rate)],
  ["Median time to merge", (g) => duration(g.median_merge_seconds)],
  ["Median lines", (g) => g.median_lines ?? "–"],
];

function Table({ title, rows }: { title: string; rows: TrackRecordGroup[] }) {
  return <section aria-label={title} className="space-y-2">
    <h2 className="font-semibold text-white">{title}</h2>
    <div className="overflow-x-auto rounded-2xl border border-white/10">
      <table className="w-full min-w-[46rem] text-left text-xs">
        <thead className="text-slate-400">
          <tr>
            <th scope="col" className="px-3 py-2 font-medium">Group</th>
            {COLUMNS.map(([name]) => <th key={name} scope="col" className="px-3 py-2 text-right font-medium">{name}</th>)}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => <tr key={row.key} className="border-t border-white/8 text-slate-200">
            <th scope="row" className="px-3 py-2 font-medium text-white">{row.key}</th>
            {COLUMNS.map(([name, value]) => <td key={name} className="px-3 py-2 text-right tabular-nums">{value(row)}</td>)}
          </tr>)}
        </tbody>
      </table>
    </div>
  </section>;
}

export function TrackRecordPanel({ onError }: { onError: (err: unknown) => void }) {
  const [record, setRecord] = useState<TrackRecord | null>(null);
  useEffect(() => { api.trackRecord().then(setRecord).catch(onError); }, []);
  return <section aria-label="Track record" className="max-w-5xl space-y-5 p-5 text-sm text-slate-300">
    <p>How you treated each pull request the fleet opened, by its review risk, tier and model. The scanner records a pull request once it closes; this page only reads that record.</p>
    {!record ? <p role="status">Loading the track record…</p> : record.settled === 0 ?
      <p role="status">No closed fleet pull requests are recorded yet{record.open ? ` (${record.open} still open)` : ""}.</p> : <>
        <p role="status">{record.settled} closed pull requests{record.since ? ` since ${record.since.slice(0, 10)}` : ""}; {record.open} still open. Unchanged rate leaves out pull requests the fleet withdrew itself.</p>
        <Table title="By risk" rows={record.by_risk} />
        <Table title="By tier" rows={record.by_tier} />
        <Table title="By model" rows={record.by_model} />
      </>}
  </section>;
}
