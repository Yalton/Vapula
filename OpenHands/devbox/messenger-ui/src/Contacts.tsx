import { Contact } from "./api";

export function Contacts({ contacts, selected, onSelect }:
  { contacts: Contact[]; selected: Contact | null; onSelect: (c: Contact) => void }) {
  return (
    <nav className="border-r border-neutral-800 p-2">
      {contacts.map((c) => (
        <button key={c.id} onClick={() => onSelect(c)}
          className={`block w-full rounded px-3 py-2 text-left ${selected?.id === c.id ? "bg-neutral-800" : ""}`}>
          <div>{c.name}</div>
          <div className="text-xs text-neutral-500">{c.provider ?? c.tier} · {c.modes.join(", ")}</div>
        </button>
      ))}
    </nav>
  );
}
