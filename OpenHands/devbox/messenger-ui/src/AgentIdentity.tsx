import { Contact } from "./api";

const identities: Record<string, { name: string; handle: string; color: string; accent: string; face: string }> = {
  local: { name: "Forge", handle: "@forge", color: "#2e3b46", accent: "#f0a86b", face: "#ffd2a7" },
  claude: { name: "Clio", handle: "@clio", color: "#47364d", accent: "#d6a6ed", face: "#f8d2bb" },
  codex: { name: "Vector", handle: "@vector", color: "#24434b", accent: "#74d6cf", face: "#bcece3" },
  frontier: { name: "Nova", handle: "@nova", color: "#493646", accent: "#f2a9bd", face: "#ffddc4" },
};

export function agentIdentity(contact: Pick<Contact, "id" | "name"> | string) {
  const id = typeof contact === "string" ? contact : contact.id;
  const fallback = typeof contact === "string" ? contact : contact.name;
  return identities[id] ?? { name: fallback, handle: `@${id}`, color: "#374151", accent: "#c4b5fd", face: "#e5e7eb" };
}

export function AgentAvatar({ contact, size = 44 }: { contact: Pick<Contact, "id" | "name"> | string; size?: number }) {
  const id = typeof contact === "string" ? contact : contact.id;
  const identity = agentIdentity(contact);
  return <svg width={size} height={size} viewBox="0 0 64 64" role="img" aria-label={`${identity.name} avatar`}
    className="shrink-0 rounded-2xl ring-1 ring-white/10">
    <rect width="64" height="64" rx="18" fill={identity.color} />
    <circle cx="50" cy="13" r="16" fill={identity.accent} opacity=".12" />
    <path d="M11 64c1-17 10-24 21-24s20 7 21 24" fill={identity.accent} opacity=".8" />
    {id === "codex" ? <>
      <path d="M18 24 32 15l14 9v13L32 46 18 37Z" fill={identity.face} />
      <path d="M23 27h18v9H23z" rx="3" fill={identity.color} />
      <circle cx="28" cy="31" r="2" fill={identity.accent} /><circle cx="36" cy="31" r="2" fill={identity.accent} />
    </> : id === "frontier" ? <>
      <path d="m32 13 5 11 12 2-9 8 2 12-10-6-10 6 2-12-9-8 12-2Z" fill={identity.face} />
      <circle cx="28" cy="31" r="1.5" fill={identity.color} /><circle cx="36" cy="31" r="1.5" fill={identity.color} />
    </> : <>
      <ellipse cx="32" cy="31" rx="13" ry="15" fill={identity.face} />
      {id === "claude" ? <>
        <path d="M19 27c0-11 7-16 13-16 9 0 15 7 13 18-4-8-8-10-13-10-6 5-9 7-13 8Z" fill={identity.accent} />
        <path d="M23 31h8m2 0h8" stroke={identity.color} strokeWidth="2" />
        <circle cx="27" cy="31" r="4" fill="none" stroke={identity.color} strokeWidth="2" />
        <circle cx="37" cy="31" r="4" fill="none" stroke={identity.color} strokeWidth="2" />
      </> : <>
        <path d="M18 27c0-13 8-17 14-17 9 0 15 7 14 18l-7-8-11 2-10 5Z" fill={identity.accent} />
        <path d="M23 29h18" stroke={identity.color} strokeWidth="2" />
      </>}
      <circle cx="27" cy="33" r="1.5" fill={identity.color} /><circle cx="37" cy="33" r="1.5" fill={identity.color} />
      <path d="M29 39q3 2 6 0" fill="none" stroke={identity.color} strokeWidth="1.5" strokeLinecap="round" />
    </>}
  </svg>;
}
