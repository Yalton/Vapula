import { ReactNode } from "react";
import { Contact } from "./api";
import { AgentAvatar, agentIdentity } from "./AgentIdentity";

export function Contacts({ contacts, selected, onSelect, alerts }:
  { contacts: Contact[]; selected: Contact | null; onSelect: (c: Contact) => void; alerts?: ReactNode }) {
  return <nav aria-label="Agents" className="flex min-h-0 flex-col border-r border-white/8 bg-[#101626] px-2 py-5 max-sm:px-1.5">
    <div className="mb-5 flex items-center gap-3 px-3 max-lg:justify-center max-lg:px-0">
      <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-2xl bg-violet-400/15 text-xl text-violet-200 ring-1 ring-violet-300/20">✦</div>
      <div className="min-w-0 max-lg:hidden"><div className="truncate text-sm font-semibold tracking-tight text-white">Fleet Messenger</div><div className="text-[11px] text-slate-500">AGENT WORKSPACE</div></div>
    </div>
    {alerts}
    <div className="px-3 pb-3 text-[11px] font-semibold uppercase tracking-[.16em] text-slate-500 max-lg:hidden">Your agents</div>
    <div className="space-y-1.5">
      {contacts.map((c) => {
        const identity = agentIdentity(c);
        const active = selected?.id === c.id;
        return <button key={c.id} onClick={() => onSelect(c)} aria-current={active ? "page" : undefined}
          className={`flex w-full items-center gap-3 rounded-2xl px-2.5 py-2.5 text-left transition max-lg:justify-center max-lg:px-1.5 ${active ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
          <AgentAvatar contact={c} size={42} />
          <span className="min-w-0 max-lg:hidden">
            <span className="block truncate text-sm font-semibold text-slate-100">{identity.name}</span>
            <span className="block truncate text-xs text-slate-400">{identity.handle} · {c.engine || c.provider || c.tier}</span>
          </span>
        </button>;
      })}
    </div>
    <div className="mt-auto px-3 pt-5 text-xs leading-5 text-slate-500 max-lg:hidden">Choose an agent to view their tasks and conversations.</div>
  </nav>;
}
