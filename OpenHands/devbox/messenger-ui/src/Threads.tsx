import { useEffect, useRef, useState } from "react";
import { api, Contact, isAuthLost, Thread } from "./api";
import { NewTask } from "./NewTask";

export function Threads({ contact, selected, onSelect, onAuthLost }:
  { contact: Contact; selected: Thread | null; onSelect: (t: Thread) => void; onAuthLost: () => void }) {
  const [threads, setThreads] = useState<Thread[]>([]);
  const [error, setError] = useState("");
  const current = useRef(contact.id);
  const load = () => {
    const wanted = contact.id;
    return api.threads(wanted)
      .then((list) => { if (current.current === wanted) { setThreads(list); setError(""); } })
      .catch((err) => {
        if (current.current !== wanted) return;
        if (isAuthLost(err)) onAuthLost();
        else setError(`Could not load threads: ${err.message}`);
      });
  };
  useEffect(() => {
    current.current = contact.id;
    setThreads([]);
    setError("");
    load();
    const t = setInterval(load, 5000);
    return () => { clearInterval(t); current.current = ""; };
  }, [contact.id]);
  return (
    <section className="flex flex-col border-r border-neutral-800">
      {contact.modes.includes("direct") && <NewTask contact={contact} onCreated={(t) => { load(); onSelect(t); }} />}
      {error && <p className="px-3 py-2 text-sm text-red-400" role="alert">{error}</p>}
      <ul className="flex-1 overflow-y-auto">
        {threads.map((t) => (
          <li key={t.id}>
            <button onClick={() => onSelect(t)}
              className={`block w-full px-3 py-2 text-left ${selected?.id === t.id ? "bg-neutral-800" : ""}`}>
              <div className="truncate">{t.kind === "ticket" ? `#${t.issue ?? ""} ${t.title ?? ""}` : t.instruction}</div>
              <div className="text-xs text-neutral-500">{t.repo || "new repository"} · {t.state}{t.beads?.length ? ` · ${t.bead_seq}/${t.beads.length}` : ""}{t.readonly ? " · ticket" : ""}</div>
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}
