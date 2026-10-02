import { FormEvent, useState } from "react";
import { api, Contact, Thread } from "./api";

export function NewTask({ contact, onCreated }: { contact: Contact; onCreated: (t: Thread) => void }) {
  const [repo, setRepo] = useState("");
  const [instruction, setInstruction] = useState("");
  const [error, setError] = useState("");
  const submit = (e: FormEvent) => {
    e.preventDefault();
    api.create(contact.id, repo.trim(), instruction).then((t) => { setInstruction(""); setError(""); onCreated(t); })
      .catch((err) => setError(err.message));
  };
  return (
    <form onSubmit={submit} className="flex flex-col gap-2 border-b border-neutral-800 p-3">
      <input aria-label="Repository" placeholder="owner/repo" value={repo} onChange={(e) => setRepo(e.target.value)}
        className="rounded bg-neutral-800 px-2 py-1" />
      <textarea aria-label="Instruction" placeholder={`What should ${contact.name} do?`} value={instruction}
        onChange={(e) => setInstruction(e.target.value)} rows={3} className="rounded bg-neutral-800 px-2 py-1" />
      <button className="rounded bg-violet-700 px-2 py-1">Send</button>
      {error && <p className="text-sm text-red-400">{error}</p>}
    </form>
  );
}
