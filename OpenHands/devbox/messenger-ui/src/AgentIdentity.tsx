import { Contact } from "./api";

const identities: Record<string, { name: string; handle: string; avatar: string }> = {
  local: { name: "Forge", handle: "@forge", avatar: "/avatars/forge.webp" },
  claude: { name: "Clio", handle: "@clio", avatar: "/avatars/clio.webp" },
  codex: { name: "Vector", handle: "@vector", avatar: "/avatars/vector.webp" },
  frontier: { name: "Nova", handle: "@nova", avatar: "/avatars/nova.webp" },
};

export function agentIdentity(contact: Pick<Contact, "id" | "name"> | string) {
  const id = typeof contact === "string" ? contact : contact.id;
  const fallback = typeof contact === "string" ? contact : contact.name;
  return identities[id] ?? { name: fallback, handle: `@${id}`, avatar: "" };
}

export function AgentAvatar({ contact, size = 44 }: { contact: Pick<Contact, "id" | "name"> | string; size?: number }) {
  const identity = agentIdentity(contact);
  const className = "shrink-0 rounded-2xl object-cover ring-1 ring-white/10";
  return identity.avatar
    ? <img src={identity.avatar} alt={`${identity.name} avatar`} width={size} height={size} className={className} />
    : <span role="img" aria-label={`${identity.name} avatar`} style={{ width: size, height: size }}
        className={`${className} flex items-center justify-center bg-slate-700 text-sm font-semibold text-white`}>{identity.name.slice(0, 1)}</span>;
}
