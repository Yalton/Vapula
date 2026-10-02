import { useEffect, useState } from "react";
import { api, Contact, Thread } from "./api";
import { NewTask } from "./NewTask";

export function Threads({ contact, selected, onSelect }:
  { contact: Contact; selected: Thread | null; onSelect: (t: Thread) => void }) {
  const [threads, setThreads] = useState<Thread[]>([]);
  const load = () => api.threads(contact.id).then(setThreads).catch(() => {});
  useEffect(() => { load(); const t = setInterval(load, 5000); return () => clearInterval(t); }, [contact.id]);
  return (
    <section className="flex flex-col border-r border-neutral-800">
      {contact.modes.includes("direct") && <NewTask contact={contact} onCreated={(t) => { load(); onSelect(t); }} />}
      <ul className="flex-1 overflow-y-auto">
        {threads.map((t) => (
          <li key={t.id}>
            <button onClick={() => onSelect(t)}
              className={`block w-full px-3 py-2 text-left ${selected?.id === t.id ? "bg-neutral-800" : ""}`}>
              <div className="truncate">{t.kind === "ticket" ? `#${t.issue ?? ""} ${t.title ?? ""}` : t.instruction}</div>
              <div className="text-xs text-neutral-500">{t.repo} · {t.state}{t.readonly ? " · ticket" : ""}</div>
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}
