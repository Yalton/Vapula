import { useState } from "react";
import { OperatorInstallReply } from "./api";

const field = "mt-1 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-slate-100 outline-none focus:border-violet-300/50";

export function InstallSettings({ reply, busy, onSave }: {
  reply: OperatorInstallReply; busy: boolean; onSave: (values: Record<string, string>) => void;
}) {
  const [values, setValues] = useState(reply.values);
  return <div className="space-y-3 rounded-2xl border border-white/10 p-4">
    <h2 className="font-semibold text-white">Host and service settings</h2>
    <p>{reply.pending_deploy ? "Saved on the host; run a guarded deploy to apply all affected services." :
      "These host values are active. Saving a change requires a guarded deploy."}</p>
    <p className="text-xs text-slate-400">The host file becomes the source for later deploys after the first save here. The deploy destination stays on the deploying machine.</p>
    <div className="grid gap-3 sm:grid-cols-2">
      {Object.entries(reply.fields).map(([key, description]) => <div key={key}>
        <label className="block text-xs font-medium text-slate-300" htmlFor={`install-${key}`}>{key}</label>
        <input id={`install-${key}`} className={field} value={values[key] ?? ""}
          onChange={(event) => setValues({ ...values, [key]: event.target.value })} />
        <p className="mt-1 text-xs text-slate-400">{description}</p>
      </div>)}
    </div>
    <button type="button" onClick={() => onSave(values)} disabled={busy}
      className="rounded-xl bg-violet-400 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:opacity-50">
      Save host settings
    </button>
  </div>;
}
