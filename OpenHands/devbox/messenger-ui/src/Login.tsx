import { FormEvent, useState } from "react";
import { api } from "./api";

export function Login({ onDone }: { onDone: () => void }) {
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const submit = (e: FormEvent) => {
    e.preventDefault();
    api.login(password).then(onDone).catch(() => setError("Wrong password"));
  };
  return (
    <form onSubmit={submit} className="mx-auto mt-40 flex w-72 flex-col gap-3 text-neutral-100">
      <h1 className="text-xl">Fleet Messenger</h1>
      <input aria-label="Password" type="password" value={password} onChange={(e) => setPassword(e.target.value)}
        className="rounded bg-neutral-800 px-3 py-2" autoFocus />
      <button className="rounded bg-violet-700 px-3 py-2">Sign in</button>
      {error && <p className="text-red-400">{error}</p>}
    </form>
  );
}
