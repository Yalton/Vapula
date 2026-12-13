import { ConfigValue, EffectiveConfig } from "./api";

/** The service values vapulad started with, read-only: they come from its env file on the host. */
export function InstallSettings({ config }: { config: EffectiveConfig }) {
  return <div className="space-y-3 rounded-2xl border border-white/10 p-4">
    <h2 className="font-semibold text-white">Host and service settings</h2>
    <p>Read from Vapula's environment file on the host when it starts. To change one, edit that file through the deploy, then restart Vapula. Secrets show only as set or not set.</p>
    <ValueList label="Host and service settings" values={config.service} />
    <details>
      <summary className="cursor-pointer text-sm font-medium">Limits</summary>
      <ValueList label="Limits" values={config.limits} />
    </details>
  </div>;
}

export function ValueList({ label, values }: { label: string; values: ConfigValue[] }) {
  return <dl aria-label={label} className="mt-2 grid gap-x-4 gap-y-2 text-xs sm:grid-cols-[minmax(10rem,auto)_1fr]">
    {values.map((v) => <div key={v.key} className="contents">
      <dt className="font-mono text-slate-300">{v.key}</dt>
      <dd className="min-w-0 break-words text-slate-100">{v.value || <span className="text-slate-500">empty</span>}
        <span className="ml-2 text-slate-500">({v.source})</span>
        {v.note && <span className="block text-slate-400">{v.note}</span>}</dd>
    </div>)}
  </dl>;
}
