import { useEffect, useState } from "react";
import { MessageCircleMore, Sparkles } from "lucide-react";
import "./shims/i18n";
import { api, Approvals as ApprovalsData, ConnectedAgent, Contact, inboxCount as countInbox, isAnswered, isAuthLost, Thread } from "./api";
import { Approvals } from "./Approvals";
import { Login } from "./Login";
import { Contacts } from "./Contacts";
import { Alerts } from "./Alerts";
import { Threads } from "./Threads";
import { ThreadView } from "./ThreadView";
import { Settings } from "./Settings";
import { MaintainedRepos } from "./MaintainedRepos";
import { ConnectedAgents } from "./ConnectedAgents";
import { Projects } from "./Projects";
import { Inbox } from "./Inbox";

const firstActive = (list: Contact[]) => list.find((c) => !c.archived) ?? list[0] ?? null;

export function App() {
  const [authed, setAuthed] = useState<boolean | null>(null);
  const [contacts, setContacts] = useState<Contact[]>([]);
  const [contact, setContact] = useState<Contact | null>(null);
  const [thread, setThread] = useState<Thread | null>(null);
  const [listVersion, setListVersion] = useState(0);
  const [connectedAgents, setConnectedAgents] = useState<ConnectedAgent[] | null>(null);
  const [connectedError, setConnectedError] = useState("");
  // The middle column: one agent's chats, or the unified Projects view (epics + team jobs).
  const [pane, setPane] = useState<"agents" | "maintained" | "connected" | "projects" | "inbox">("agents");
  const [projectMode, setProjectMode] = useState<"epics" | "team">("epics");
  const [inboxCount, setInboxCount] = useState(0);
  // Questions agent sessions queued for the owner (vap-zm2c), loaded by the Inbox list and shown beside it.
  const [approvals, setApprovals] = useState<ApprovalsData | null>(null);
  const [approvalRepo, setApprovalRepo] = useState<string | null>(null);
  const [inboxVersion, setInboxVersion] = useState(0);
  const [page, setPage] = useState<"main" | "settings">(window.location.pathname === "/settings" ? "settings" : "main");

  useEffect(() => {
    const onPop = () => setPage(window.location.pathname === "/settings" ? "settings" : "main");
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  useEffect(() => {
    if (authed !== null) return;
    api.contacts().then((c) => { setContacts(c); setContact(firstActive(c)); setAuthed(true); openLinked(c); })
      .catch(() => setAuthed(false));
  }, [authed]);

  useEffect(() => {
    if (authed !== true) return;
    let active = true;
    const refresh = () => api.connectedAgents().then((rows) => {
      if (active) { setConnectedAgents(rows); setConnectedError(""); }
    }).catch((err) => {
      if (!active) return;
      if (isAuthLost(err)) setAuthed(false);
      else if (err?.status === 404) setConnectedAgents(null);
      else setConnectedError("Could not refresh connected agents. Showing the last known roster.");
    });
    refresh();
    const timer = window.setInterval(refresh, 5000);
    return () => { active = false; window.clearInterval(timer); };
  }, [authed]);

  // The Inbox count beside the nav entry: threads waiting on the owner (vap-7al4).
  useEffect(() => {
    if (authed !== true) return;
    let active = true;
    const refresh = () => api.inbox().then((r) => { if (active) setInboxCount(countInbox(r)); }).catch(() => {});
    refresh();
    const timer = window.setInterval(refresh, 30000);
    return () => { active = false; window.clearInterval(timer); };
  }, [authed]);

  // Keep a job link through login until its thread opens.
  const openLinked = (list: Contact[]) => {
    const query = new URLSearchParams(window.location.search);
    const threadId = query.get("thread");
    if (query.get("pane") === "team" && threadId) {
      api.thread(threadId).then((t) => {
        if (t.kind !== "team") return;
        setThread(t); setProjectMode("team"); setPane("projects");
        window.history.replaceState(null, "", window.location.pathname);
      }).catch(() => {});
      return;
    }
    const target = list.find((c) => c.id === query.get("contact"));
    if (!target || !threadId) return;
    api.thread(threadId).then((t) => {
      setContact(target); setThread(t); setPane("agents");
      window.history.replaceState(null, "", window.location.pathname);
    }).catch(() => {});
  };

  const openThread = (contactId: string, threadId: string) => {
    const target = contacts.find((c) => c.id === contactId);
    if (!target) return;
    api.thread(threadId).then((t) => { setContact(target); setThread(t); setPane("agents"); })
      .catch((err) => { if (isAuthLost(err)) setAuthed(false); });
  };

  const go = (next: "main" | "settings") => {
    if (next !== page) window.history.pushState(null, "", next === "settings" ? "/settings" : "/");
    setPage(next);
  };

  // After a settings save: new names, pictures and agents, keeping the selected agent when it remains.
  const refreshContacts = () => {
    api.contacts().then((list) => {
      setContacts(list);
      setContact((current) => list.find((c) => c.id === current?.id) ?? firstActive(list));
    }).catch((err) => { if (isAuthLost(err)) setAuthed(false); });
  };

  if (authed === false) return <Login onDone={() => setAuthed(null)} />;
  if (authed === null) return <div className="flex min-h-screen items-center justify-center bg-(--app-bg) text-slate-400" role="status">Opening Vapula…</div>;
  const focusedTeam = page === "main" && thread?.kind === "team";
  return <div className={`messenger-shell grid h-dvh min-h-[36rem] overflow-hidden text-slate-100 ${focusedTeam
    ? "grid-cols-[minmax(0,1fr)]" : "grid-cols-[14rem_22rem_minmax(0,1fr)] max-lg:grid-cols-[5.5rem_20rem_minmax(0,1fr)] max-sm:grid-cols-[4.5rem_minmax(0,1fr)]"}`}>
    {!focusedTeam && <Contacts contacts={contacts} selected={page === "settings" || pane !== "agents" ? null : contact}
      onSelect={(c) => { setContact(c); setThread(null); setPane("agents"); go("main"); }} onSettings={() => go("settings")}
      onMaintained={() => { setThread(null); setPane("maintained"); go("main"); }} maintainedActive={page === "main" && pane === "maintained"}
      onProjects={() => { setThread(null); setPane("projects"); go("main"); }} projectsActive={page === "main" && pane === "projects"}
      onInbox={() => { setThread(null); setApprovalRepo(null); setPane("inbox"); go("main"); }} inboxActive={page === "main" && pane === "inbox"} inboxCount={inboxCount}
      onConnected={connectedAgents === null ? undefined : () => { setThread(null); setPane("connected"); go("main"); }}
      connectedActive={page === "main" && pane === "connected"} connectedCount={connectedAgents?.length ?? 0}
      alerts={<Alerts onOpenThread={(contactId, threadId) => { go("main"); openThread(contactId, threadId); }} onAuthLost={() => setAuthed(false)} />} />}
    {page === "settings" ? <div className="col-span-2 min-h-0 min-w-0 max-sm:col-span-1">
      <Settings contacts={contacts} onBack={() => go("main")} onSaved={refreshContacts} onAuthLost={() => setAuthed(false)} />
    </div> : pane === "projects" && !focusedTeam ? <Projects contacts={contacts} onAuthLost={() => setAuthed(false)}
      onOpenThread={openThread} mode={projectMode} onModeChange={setProjectMode}
      selectedTeam={thread} onSelectTeam={setThread} /> : pane === "maintained" ? <MaintainedRepos onAuthLost={() => setAuthed(false)} /> : pane === "connected" ?
      <ConnectedAgents agents={connectedAgents ?? []} error={connectedError} /> : <>
    {!focusedTeam && (pane === "inbox" ? <div className={`min-h-0 ${thread || approvalRepo !== null ? "max-sm:hidden" : ""}`}>
      <Inbox selected={thread} onSelect={(next) => { setThread(next); setApprovalRepo(null); }}
        selectedRepo={approvalRepo} onSelectRepo={(repo) => { setThread(null); setApprovalRepo(repo); }}
        onCount={setInboxCount} onAuthLost={() => setAuthed(false)} refreshKey={inboxVersion}
        onApprovals={(data) => {
          setApprovals(data);
          setApprovalRepo((repo) => data.open.some((batch) => batch.repo === repo
            && batch.items.some((item) => !isAnswered(item))) ? repo : null);
        }} />
    </div> : contact && <div className={`min-h-0 ${thread ? "max-sm:hidden" : ""}`}>
      <Threads key={contact.id} contact={contact} selected={thread} onSelect={setThread}
        refreshKey={listVersion} onAuthLost={() => setAuthed(false)} />
    </div>)}
    {thread ? <div className={focusedTeam ? "min-h-0 min-w-0 overflow-hidden" : "min-h-0 min-w-0 overflow-hidden max-sm:col-start-2"}>
      <ThreadView key={thread.id} threadId={thread.id} contacts={contacts}
        contact={thread.kind === "team" ? null : pane === "inbox" ? contacts.find((c) => c.id === thread.contact) ?? null : contact}
        onBack={() => { setThread(null); if (thread.kind === "team") { setProjectMode("team"); setPane("projects"); } }}
        onDeleted={() => { setThread(null); if (thread.kind === "team") { setProjectMode("team"); setPane("projects"); } setListVersion((version) => version + 1); }}
        onAuthLost={() => setAuthed(false)} />
    </div> : pane === "inbox" && approvals && approvalRepo !== null ? <div className="min-h-0 min-w-0 max-sm:col-start-2">
      <Approvals key={approvalRepo} repo={approvalRepo} data={approvals} onBack={() => setApprovalRepo(null)}
        onChanged={() => setInboxVersion((version) => version + 1)} onAuthLost={() => setAuthed(false)} />
    </div> : <main className="flex min-w-0 items-center justify-center bg-(--surface-main) max-sm:hidden">
      <div className="max-w-md px-8 text-center">
        <div className="mx-auto mb-7 flex h-20 w-20 items-center justify-center rounded-3xl bg-violet-400/10 text-violet-200 ring-1 ring-violet-300/15"><MessageCircleMore size={35} /></div>
        <h1 className="text-2xl font-semibold tracking-tight text-white">The work, in conversation</h1>
        <p className="mt-3 text-sm leading-7 text-slate-400">Choose a task to see the plan, agent updates, and what happened along the way.</p>
        <div className="mt-7 inline-flex items-center gap-2 rounded-full border border-white/10 bg-white/5 px-4 py-2 text-xs text-slate-400"><Sparkles size={14} /> Your agents are ready when you are</div>
      </div>
    </main>}
    </>}
  </div>;
}
