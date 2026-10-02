import { useEffect, useState } from "react";
import "./shims/i18n";
import { api, Contact, Thread } from "./api";
import { Login } from "./Login";
import { Contacts } from "./Contacts";
import { Threads } from "./Threads";
import { ThreadView } from "./ThreadView";

export function App() {
  const [authed, setAuthed] = useState<boolean | null>(null);
  const [contacts, setContacts] = useState<Contact[]>([]);
  const [contact, setContact] = useState<Contact | null>(null);
  const [thread, setThread] = useState<Thread | null>(null);

  useEffect(() => {
    api.contacts().then((c) => { setContacts(c); setContact(c[0] ?? null); setAuthed(true); })
      .catch(() => setAuthed(false));
  }, [authed]);

  if (authed === false) return <Login onDone={() => setAuthed(null)} />;
  if (authed === null) return null;
  return (
    <div className="grid h-screen grid-cols-[14rem_22rem_1fr] bg-neutral-950 text-neutral-100">
      <Contacts contacts={contacts} selected={contact} onSelect={(c) => { setContact(c); setThread(null); }} />
      {contact && <Threads contact={contact} selected={thread} onSelect={setThread} onAuthLost={() => setAuthed(false)} />}
      {thread ? <ThreadView key={thread.id} threadId={thread.id} onAuthLost={() => setAuthed(false)} /> : <div className="p-6 text-neutral-500">Pick a thread</div>}
    </div>
  );
}
