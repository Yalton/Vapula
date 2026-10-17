import { Contact } from "./api";

type Identified = Pick<Contact, "id" | "name"> & Partial<Pick<Contact, "handle" | "avatar">>;

/** The name, @handle and picture the fleet settings give an agent. A bare id has no picture. */
export function agentIdentity(contact: Identified | string) {
  if (typeof contact === "string") return { name: contact, handle: `@${contact}`, avatar: "" };
  return { name: contact.name, handle: `@${contact.handle || contact.id}`, avatar: contact.avatar ?? "" };
}

export function AgentAvatar({ contact, size = 44 }: { contact: Identified | string; size?: number }) {
  const identity = agentIdentity(contact);
  const className = "shrink-0 rounded-2xl object-cover ring-1 ring-white/10";
  return identity.avatar
    ? <img src={identity.avatar} alt={`${identity.name} avatar`} width={size} height={size} className={className} />
    : <span role="img" aria-label={`${identity.name} avatar`} style={{ width: size, height: size }}
        className={`${className} flex items-center justify-center bg-slate-700 text-sm font-semibold text-white`}>{identity.name.slice(0, 1)}</span>;
}
