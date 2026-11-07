import { ReactNode, useEffect, useState } from "react";
import { Archive, ChevronRight, FolderKanban, Inbox as InboxIcon, Network, Settings as SettingsIcon, ShieldCheck, Users } from "lucide-react";
import { Contact } from "./api";
import { AgentAvatar, agentIdentity } from "./AgentIdentity";

export function Contacts({ contacts, selected, onSelect, alerts, onSettings, onTeamJobs, teamActive = false, onMaintained, maintainedActive = false,
  onProjects, projectsActive = false, onInbox, inboxActive = false, inboxCount = 0,
  onConnected, connectedActive = false, connectedCount = 0 }:
  { contacts: Contact[]; selected: Contact | null; onSelect: (c: Contact) => void; alerts?: ReactNode;
    onSettings?: () => void; onTeamJobs?: () => void; teamActive?: boolean;
    onMaintained?: () => void; maintainedActive?: boolean;
    onProjects?: () => void; projectsActive?: boolean;
    onInbox?: () => void; inboxActive?: boolean; inboxCount?: number;
    onConnected?: () => void; connectedActive?: boolean; connectedCount?: number }) {
  const archived = contacts.filter((c) => c.archived);
  const [archiveOpen, setArchiveOpen] = useState(false);
  // A selected archived agent (e.g. from a deep link) must be visible in the list.
  useEffect(() => { if (selected?.archived) setArchiveOpen(true); }, [selected?.id, selected?.archived]);
  const row = (c: Contact) => {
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
  };
  return <nav aria-label="Agents" className="flex min-h-0 flex-col border-r border-white/8 bg-(--surface-band) px-2 py-5 max-sm:px-1.5">
    <div className="mb-5 flex items-center gap-3 px-3 max-lg:justify-center max-lg:px-0">
      <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-2xl bg-violet-400/15 text-xl text-violet-200 ring-1 ring-violet-300/20">✦</div>
      <div className="min-w-0 max-lg:hidden"><div className="truncate text-sm font-semibold tracking-tight text-white">Vapula</div><div className="text-[11px] text-slate-500">AGENT WORKSPACE</div></div>
    </div>
    {alerts}
    {onInbox && <button onClick={onInbox} aria-current={inboxActive ? "page" : undefined} aria-label="Inbox" title="Inbox"
      className={`mb-4 flex w-full items-center gap-3 rounded-2xl px-2.5 py-2.5 text-left transition max-lg:justify-center max-lg:px-1.5 ${inboxActive ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
      <span className="relative flex h-[42px] w-[42px] shrink-0 items-center justify-center rounded-2xl bg-violet-400/15 text-violet-200 ring-1 ring-violet-300/20"><InboxIcon size={20} aria-hidden="true" />
        {inboxCount > 0 && <span data-testid="inbox-count" className="absolute -right-1 -top-1 min-w-5 rounded-full bg-amber-300 px-1 text-center text-[11px] font-semibold text-slate-950">{inboxCount}</span>}</span>
      <span className="min-w-0 max-lg:hidden"><span className="block truncate text-sm font-semibold text-slate-100">Inbox{inboxCount > 0 ? ` (${inboxCount})` : ""}</span>
        <span className="block truncate text-xs text-slate-400">Agents waiting on you</span></span>
    </button>}
    {onTeamJobs && <button onClick={onTeamJobs} aria-current={teamActive ? "page" : undefined} aria-label="Team jobs" title="Team jobs"
      className={`mb-4 flex w-full items-center gap-3 rounded-2xl px-2.5 py-2.5 text-left transition max-lg:justify-center max-lg:px-1.5 ${teamActive ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
      <span className="flex h-[42px] w-[42px] shrink-0 items-center justify-center rounded-2xl bg-violet-400/15 text-violet-200 ring-1 ring-violet-300/20"><Users size={20} aria-hidden="true" /></span>
      <span className="min-w-0 max-lg:hidden">
        <span className="block truncate text-sm font-semibold text-slate-100">Team jobs</span>
        <span className="block truncate text-xs text-slate-400">A lead and builders together</span>
      </span>
    </button>}
    {onProjects && <button onClick={onProjects} aria-current={projectsActive ? "page" : undefined} aria-label="Projects" title="Projects"
      className={`mb-4 flex w-full items-center gap-3 rounded-2xl px-2.5 py-2.5 text-left transition max-lg:justify-center max-lg:px-1.5 ${projectsActive ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
      <span className="flex h-[42px] w-[42px] shrink-0 items-center justify-center rounded-2xl bg-violet-400/15 text-violet-200 ring-1 ring-violet-300/20"><FolderKanban size={20} aria-hidden="true" /></span>
      <span className="min-w-0 max-lg:hidden"><span className="block truncate text-sm font-semibold text-slate-100">Projects</span>
        <span className="block truncate text-xs text-slate-400">Epics run by one agent</span></span>
    </button>}
    {onMaintained && <button onClick={onMaintained} aria-current={maintainedActive ? "page" : undefined} aria-label="Maintained repos" title="Maintained repos"
      className={`mb-4 flex w-full items-center gap-3 rounded-2xl px-2.5 py-2.5 text-left transition max-lg:justify-center max-lg:px-1.5 ${maintainedActive ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
      <span className="flex h-[42px] w-[42px] shrink-0 items-center justify-center rounded-2xl bg-violet-400/15 text-violet-200 ring-1 ring-violet-300/20"><ShieldCheck size={20} aria-hidden="true" /></span>
      <span className="min-w-0 max-lg:hidden"><span className="block truncate text-sm font-semibold text-slate-100">Maintained repos</span>
        <span className="block truncate text-xs text-slate-400">Scans and enrollment</span></span>
    </button>}
    {onConnected && <button onClick={onConnected} aria-current={connectedActive ? "page" : undefined} aria-label="Connected agents" title="Connected agents"
      className={`mb-4 flex w-full items-center gap-3 rounded-2xl px-2.5 py-2.5 text-left transition max-lg:justify-center max-lg:px-1.5 ${connectedActive ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
      <span className="flex h-[42px] w-[42px] shrink-0 items-center justify-center rounded-2xl bg-violet-400/15 text-violet-200 ring-1 ring-violet-300/20"><Network size={20} aria-hidden="true" /></span>
      <span className="min-w-0 max-lg:hidden">
        <span className="block truncate text-sm font-semibold text-slate-100">Connected agents ({connectedCount})</span>
        <span className="block truncate text-xs text-slate-400">Live sessions across repositories</span>
      </span>
    </button>}
    <div className="px-3 pb-3 text-[11px] font-semibold uppercase tracking-[.16em] text-slate-500 max-lg:hidden">Your agents</div>
    <div className="space-y-1.5">
      {contacts.filter((c) => !c.archived).map(row)}
    </div>
    {archived.length > 0 && <details className="group mt-4" open={archiveOpen} onToggle={(e) => setArchiveOpen(e.currentTarget.open)}>
      <summary aria-label={`Archived (${archived.length})`} title={`Archived (${archived.length})`}
        className="flex cursor-pointer items-center gap-1.5 truncate px-3 text-[11px] font-semibold uppercase tracking-[.16em] text-slate-500 max-lg:justify-center max-lg:px-0">
        <ChevronRight size={14} aria-hidden="true" className="shrink-0 transition-transform group-open:rotate-90" />
        <Archive size={14} aria-hidden="true" className="lg:hidden" />
        <span className="max-lg:hidden">Archived ({archived.length})</span>
        <span className="lg:hidden">{archived.length}</span></summary>
      <div className="mt-2 space-y-1.5">{archived.map(row)}</div>
    </details>}
    <div className="mt-auto px-3 pt-5 text-xs leading-5 text-slate-500 max-lg:hidden">Choose an agent to view their tasks and conversations.</div>
    {onSettings && <button onClick={onSettings} aria-label="Settings" title="Settings"
      className="mt-3 flex items-center gap-2 rounded-xl px-2.5 py-2 text-xs text-slate-400 transition hover:bg-white/5 hover:text-slate-200 max-lg:mt-auto max-lg:justify-center">
      <SettingsIcon size={16} aria-hidden="true" /><span className="max-lg:hidden">Settings</span></button>}
  </nav>;
}
