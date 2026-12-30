import { ChangeEvent, useEffect, useRef, useState } from "react";
import { Archive, ArrowDown, ArrowLeft, ArrowUp, GripVertical, Plus, Trash2, Upload } from "lucide-react";
import { AgentSettings, ApiError, api, CliProvider, Contact, CredentialStatus, EngineOption, EngineOptions, EngineSettings, FleetLimits, FleetSettings, FrontierProviderOption, isAuthLost, LocalProvider, ModelsReply, ModelSubstitute, EffectiveConfig, OperatorConfigReply, ProviderSignIn, Team } from "./api";
import { ProviderSignIns, SignedOutNotice } from "./ProviderSignIn";
import { AgentAvatar } from "./AgentIdentity";
import { FieldMessage, type FieldError } from "./FieldMessage";
import { RepairSettings } from "./RepairSettings";
import { ScannerTrustSettings } from "./ScannerTrustSettings";
import { DEFAULT_ORDER, OtherConfigOverview, TechnicalDetails } from "./OtherConfiguration";
import { CredentialSettings } from "./CredentialSettings";
import { TrackRecordPanel } from "./TrackRecord";
import { ReviewerSettings } from "./ReviewerSettings";
import { defaultTeam, TeamForm, useTeamLimits } from "./TeamForm";

const LOCAL_PROVIDERS: string[] = ["local"];
const isLocal = (provider: string): provider is LocalProvider => LOCAL_PROVIDERS.includes(provider);
const MODES = [{ value: "direct", label: "Direct tasks" }, { value: "tickets", label: "Tickets" }];
const AGENT_FIELDS = ["name", "handle", "engine", "engine.model", "engine.models.claude", "engine.models.codex",
  "engine.models.antigravity", "engine.fallback_model", "modes", "archived", "past_usage_gate", "max_concurrent",
  "idle_minutes"];
// Worker idle stop (go/internal/harnesses DefaultIdleMinutes): the server's default when a file leaves it out.
// There is no wall-clock limit on a worker.
const DEFAULT_IDLE_MINUTES = 30;
const idleOf = (agent: AgentSettings) => agent.idle_minutes ?? DEFAULT_IDLE_MINUTES;
const wholeIn = (value: unknown, low: number, high: number) =>
  typeof value === "number" && Number.isInteger(value) && value >= low && value <= high;
const FLEET_FIELDS = ["fleet.usage_threshold", "fleet.local_endpoint", "fleet.review_agents",
  "fleet.watch_default_branch", "fleet.repair_contact",
  ...["claude", "antigravity", "codex"].map((p) => `fleet.review_models.${p}`)];
const TEAM_FIELDS = ["team.lead", "team.builders", "team.piece_reviewer", "team.final_reviewer", "team.max_parallel"];
const TABS = { agents: "Agents", fleet: "Fleet", team: "Default team", providers: "Providers", record: "Track record", other: "Other configuration" } as const;
const CONFLICT = "settings changed elsewhere; reload and reapply";
const AVATAR_SIZE = 256;
const input = "mt-1 w-full rounded-xl border border-white/10 bg-(--surface-input) px-3 py-2 text-sm text-slate-100 outline-none focus:border-violet-300/50";
const label = "block text-xs font-medium text-slate-300";
const button = "inline-flex items-center gap-1.5 rounded-xl border border-white/10 px-3 py-2 text-xs text-slate-200 hover:bg-white/5 disabled:opacity-50";

// An agent's fields in one order, without empty ones, so a draft compares equal to what was saved.
const sameAgent = (a: AgentSettings, b: AgentSettings) => {
  const plain = (value: unknown): unknown => value && typeof value === "object" && !Array.isArray(value)
    ? Object.fromEntries(Object.entries(value).filter(([, v]) => v !== undefined && v !== "").sort(([x], [y]) => x.localeCompare(y)).map(([k, v]) => [k, plain(v)]))
    : value;
  return JSON.stringify(plain(a)) === JSON.stringify(plain(b));
};

const engineKey = (engine: EngineSettings) => `${engine.runtime}/${engine.provider}`;

const DEFAULT_FRONTIER_PROVIDERS: FrontierProviderOption[] = [
  { id: "claude", label: "Claude", builtin: true, required: true },
  { id: "codex", label: "Codex", builtin: true, required: true },
  { id: "antigravity", label: "Gemini (Google Antigravity)", builtin: true, required: false },
];

function engineSummary(engine: EngineSettings, options: EngineOptions | null) {
  const frontierIds = (options?.frontier_providers ?? DEFAULT_FRONTIER_PROVIDERS).map((p) => p.id);
  const model = engine.models
    ? [
        ...frontierIds.filter((id) => engine.models?.[id]).map((id) => engine.models![id]),
        ...Object.entries(engine.models).filter(([id, val]) => val && !frontierIds.includes(id)).map(([, val]) => val),
        ...(engine.fallback_model ? [`local ${engine.fallback_model}`] : []),
      ].join(" / ")
    : engine.model ?? "";
  const label = options?.engines.find((choice) => choice.value === engineKey(engine))?.label
    ?? `${engine.runtime} · ${engine.provider}`;
  return `${label} · ${model}`;
}

/** A provider change prefills that provider's model, never the old one's. */
function withEngine(current: EngineSettings, choice: EngineOption, agents: AgentSettings[], defaults: Record<string, string>): EngineSettings {
  const { runtime, provider } = choice;
  const modelFor = (target: string) => agents.find((a) => a.engine.provider === target && a.engine.model)?.engine.model
    ?? defaults[target] ?? "";
  if (provider === current.provider) {
    if (choice.model_field === "models") return { runtime, provider, models: current.models ?? { claude: modelFor("claude"), codex: modelFor("codex") },
      ...(current.fallback_model ? { fallback_model: current.fallback_model } : {}) };
    return { runtime, provider, model: current.model ?? "" };
  }
  if (choice.model_field === "models") return { runtime, provider, models: { claude: modelFor("claude"), codex: modelFor("codex") } };
  return { runtime, provider, model: modelFor(provider) };
}

const defaultMaxConcurrent = (provider: string, defaults?: Record<string, number>): number =>
  defaults?.[provider] ?? (provider === "local" ? 1 : 4);

const blankAgent = (
  choice: EngineOption,
  agents: AgentSettings[],
  defaults: Record<string, string>,
  maxConcurrentDefaults?: Record<string, number>,
): AgentSettings => ({
  id: "", name: "", handle: "", avatar: "", engine: withEngine({ runtime: "", provider: "" }, choice, agents, defaults),
  modes: ["direct"], archived: false,
  max_concurrent: defaultMaxConcurrent(choice.provider, maxConcurrentDefaults),
});

/** The agent as AgentAvatar draws it: a stored picture's URL, or its initial. */
const face = (agent: AgentSettings) => ({
  id: agent.id || "new", name: agent.name || "New agent", handle: agent.handle,
  avatar: agent.avatar ? `/avatars/${agent.avatar}` : "",
});

/** Crop the picture to a centred square at 256x256: WebP, or PNG where the browser cannot encode WebP. */
function cropToAvatar(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const image = new Image();
    image.onload = () => {
      URL.revokeObjectURL(url);
      const side = Math.min(image.naturalWidth, image.naturalHeight);
      const canvas = document.createElement("canvas");
      canvas.width = AVATAR_SIZE;
      canvas.height = AVATAR_SIZE;
      const context = canvas.getContext("2d");
      if (!context || side === 0) { reject(new Error("could not read the picture")); return; }
      context.imageSmoothingQuality = "high";
      context.drawImage(image, (image.naturalWidth - side) / 2, (image.naturalHeight - side) / 2, side, side,
        0, 0, AVATAR_SIZE, AVATAR_SIZE);
      const webp = canvas.toDataURL("image/webp", 0.9);
      resolve(webp.startsWith("data:image/webp") ? webp : canvas.toDataURL("image/png"));
    };
    image.onerror = () => { URL.revokeObjectURL(url); reject(new Error("not a picture this browser can read")); };
    image.src = url;
  });
}

type ModelProvider = string;
const OTHER = "__other__";

/** A model select over one provider's list, ending in "Other…" for a typed id. */
/** What Vapula runs in place of a named model that does not work; the owner's setting is kept.
 * nameOf gives a model's name as the picker shows it, without its "(now …)" part. */
/** others names the agent's other providers that have a model set, which run its jobs meanwhile. */
function SubstituteNote({ id, sub, provider, pinned, others, nameOf }: { id: string; sub: ModelSubstitute; provider: string; pinned: boolean; others: string[]; nameOf: (id: string) => string }) {
  // A non-breaking space keeps "Dec 28" on one line on a narrow screen.
  const dayOf = (ms: number) => new Date(ms).toLocaleDateString(undefined, { month: "short", day: "numeric" }).replace(" ", "\u00a0");
  const since = new Date(sub.since).getTime();
  const named = nameOf(sub.named);
  const headline = sub.use
    ? <>Runs for now: <code className="font-mono">{nameOf(sub.use)}</code>, a similar {provider} model.</>
    : pinned ? <>No similar model is known, so this agent's jobs still use {named}.</>
      : others.length > 0 ? <>This agent's jobs go to {others.join(" and ")} for now.</>
        : <>No other provider is on, so this agent's jobs cannot run for now.</>;
  return <div id={id} data-testid="model-substitute" className="mt-1 space-y-0.5 rounded-lg border border-sky-300/20 bg-sky-300/5 px-2 py-1.5 text-xs text-slate-300">
    <p className="text-sm font-semibold text-sky-100">{headline}</p>
    <p>{sub.reason === "missing" ? `${provider} no longer lists ${named}. Vapula checks for ${named} again every few hours.`
      : `${provider} refused ${named} on ${dayOf(since)}. Vapula tries it again on ${dayOf(since + 86_400_000)}.`}</p>
    <p>Your choice is still saved.</p>
  </div>;
}

function ModelField({ id, title, textLabel, value, listing, error, onChange, optional = false, substitute, providerLabel = "The provider", pinned = false, others = [], signedOut }: {
  id: string; title: string; textLabel: string; value: string; listing: ModelsReply | undefined;
  error: React.ReactNode; onChange: (value: string) => void; optional?: boolean; substitute?: ModelSubstitute; providerLabel?: string; pinned?: boolean; others?: string[];
  /** Shown in place of the model-list error when the provider is signed out. */
  signedOut?: React.ReactNode }) {
  const known = listing?.models ?? [];
  // With no list (loading, failed, empty) the select holds just the current value.
  const usable = known.length > 0;
  const wants = usable
    ? (value === "" ? !optional : !known.some((m) => m.id === value))
    : (!optional && value === "");
  // A list that came back empty (it cannot be read, or the provider is signed out) opens the
  // typed input by itself, optional field or not: a select of "Not set" and "Other…" hid it.
  const unlisted = listing !== undefined && !usable;
  // Once the typed input is shown it stays until the user picks from the select. It is set
  // while rendering, not in an effect: an effect left a gap after the list arrived in which
  // a pick from the select was then overwritten, leaving the typed input up.
  const [typed, setTyped] = useState(wants || unlisted);
  const [wanted, setWanted] = useState(wants);
  const [wasUnlisted, setWasUnlisted] = useState(unlisted);
  if (wants !== wanted) { setWanted(wants); setTyped(wants || unlisted); }
  // When a list arrives after all (as after a sign-in), the select takes over again.
  if (unlisted !== wasUnlisted) { setWasUnlisted(unlisted); setTyped(unlisted || wants); }
  const typing = typed || wants;
  const options = usable ? known : value ? [{ id: value, name: value }] : [];
  const text = (m: { id: string; name: string }) =>
    m.name === m.id || m.name.includes(m.id) || m.name.startsWith("Latest") ? m.name : `${m.name} (${m.id})`;
  return <div>
    <label htmlFor={id} className={label}>{title}</label>
    <select id={id} className={input} value={typing ? OTHER : value} aria-describedby={listing?.error ? `${id}-error` : undefined}
      onChange={(e) => {
        if (e.target.value === OTHER) setTyped(true); else { setTyped(false); onChange(e.target.value); }
      }}>
      {optional && <option value="">Not set (off)</option>}
      {options.map((m) => <option key={m.id} value={m.id}>{text(m)}</option>)}
      <option value={OTHER}>Other…</option>
    </select>
    {typing && <input aria-label={textLabel} className={input} value={value} onChange={(e) => onChange(e.target.value)}
      placeholder={optional ? "Not set (off): type a model name to turn it on" : "Type the model name"} />}
    {signedOut && typing && unlisted && <p className="mt-1 text-xs text-slate-300">{providerLabel} cannot list its models until it is signed in again. Type the model name above; it is saved with the agent.</p>}
    {signedOut ?? (listing?.error && <p id={`${id}-error`} className="mt-1 text-xs text-amber-300">{listing.error}</p>)}
    {/* A signed-out provider runs no model at all: the sign-in notice says so alone, and the
        substitute note comes back once it is signed in. */}
    {!signedOut && substitute && substitute.named === value && <SubstituteNote id={`${id}-substitute`} sub={substitute} provider={providerLabel} pinned={pinned} others={others}
      nameOf={(m) => (known.find((k) => k.id === m)?.name ?? m).replace(/ \(now [^)]*\)$/, "")} />}
    {error}
  </div>;
}

export function Settings({ contacts, onBack, onSaved, onAuthLost }:
  { contacts: Contact[]; onBack: () => void; onSaved: () => void; onAuthLost: () => void }) {
  const [settings, setSettings] = useState<FleetSettings | null>(null);
  const [engineOptions, setEngineOptions] = useState<EngineOptions | null>(null);
  const [fleet, setFleet] = useState<FleetLimits | null>(null);
  const [reviewDefaults, setReviewDefaults] = useState<Record<string, string>>({});
  const [draft, setDraft] = useState<AgentSettings | null>(null);
  const [team, setTeam] = useState<Team | null>(null);
  const [ownerConfig, setOwnerConfig] = useState<OperatorConfigReply | null>(null);
  const [hostConfig, setHostConfig] = useState<EffectiveConfig | null>(null);
  const [credentialStatus, setCredentialStatus] = useState<CredentialStatus | null>(null);
  // A link can open a tab: /settings?tab=providers is the sign-in alert's (vap-i6ch).
  const [tab, setTab] = useState<keyof typeof TABS>(() => {
    const asked = new URLSearchParams(window.location.search).get("tab");
    return asked && asked in TABS ? asked as keyof typeof TABS : "agents";
  });
  const [signIns, setSignIns] = useState<ProviderSignIn[] | null>(null);
  const [modelsAsked, setModelsAsked] = useState(0);
  // Each local engine's own server lists its models, fetched once per page.
  const [models, setModels] = useState<Partial<Record<ModelProvider, ModelsReply>>>({});
  // Named models Vapula runs a substitute for (vap-m8ue), read with the page.
  const [substitutes, setSubstitutes] = useState<ModelSubstitute[]>([]);
  const substituteFor = (provider: string, named: string | undefined) =>
    substitutes.find((s) => s.provider === provider && s.named === named);
  const [picture, setPicture] = useState("");
  const [error, setError] = useState<FieldError | null>(null);
  const [conflict, setConflict] = useState(false);
  const [notice, setNotice] = useState("");
  const [warnings, setWarnings] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [dragging, setDragging] = useState<number | null>(null);
  // Move buttons by "agent id:direction"; after a save the moved agent's button takes focus back.
  const moveButtons = useRef<Record<string, HTMLButtonElement | null>>({});
  const refocus = useRef<{ id: string; dir: "up" | "down" } | null>(null);

  const fail = (err: unknown) => {
    if (isAuthLost(err)) { onAuthLost(); return; }
    if (err instanceof ApiError && err.status === 409 && err.version !== null) { setConflict(true); return; }
    if (err instanceof ApiError) { setError({ field: err.field, message: err.message }); return; }
    setError({ field: "", message: err instanceof Error ? err.message : String(err) });
  };

  const load = (keep: string | null) => {
    api.settingsDetail().then(({ settings: loaded, engine_options: options, review_model_defaults: reviews }) => {
      setReviewDefaults(reviews ?? {}); setSettings(loaded); setEngineOptions(options ?? null); setFleet(loaded.fleet); setTeam(loaded.team ?? null);
      setConflict(false); setError(null); setPicture("");
      setDraft(keep && options ? loaded.agents.find((a) => a.id === keep) ?? null : null);
    }).catch(fail);
  };

  useEffect(() => { load(null); }, []);
  useEffect(() => { api.modelSubstitutes().then((r) => setSubstitutes(r.substitutes)).catch(() => setSubstitutes([])); }, [tab]);
  // Sign-in state per provider (vap-c4f8): the Providers tab, and each agent's model fields.
  const loadSignIns = () => api.providerSignIns().then((r) => setSignIns(r.providers)).catch((err) => {
    if (isAuthLost(err)) onAuthLost(); else setSignIns((known) => known ?? []);
  });
  useEffect(() => { loadSignIns(); }, [tab]);
  const signedIn = (provider: string) => {
    loadSignIns();
    setModels((known) => { const next = { ...known }; delete next[provider]; return next; });
    setModelsAsked((n) => n + 1);
  };
  const signedOut = (provider: string) => {
    // The broker's state, or the model list that could not be read for want of a sign-in.
    const row = signIns?.find((r) => r.provider === provider && (r.signed_out || models[provider]?.signed_out));
    return row && <SignedOutNotice row={row} agent={draft?.name ?? ""} onDone={() => signedIn(provider)} onAuthLost={onAuthLost} />;
  };
  const reloadOther = () => {
    begin();
    Promise.all([api.operatorConfig(), api.effectiveConfig(), api.credentialStatus()])
      .then(([owner, host, credentials]) => {
        setOwnerConfig(owner); setHostConfig(host); setCredentialStatus(credentials);
        setNotice("Reloaded other configuration");
      }).catch(fail).finally(() => setBusy(false));
  };
  useEffect(() => {
    if (tab !== "other") return;
    if (!ownerConfig) api.operatorConfig().then(setOwnerConfig).catch(fail);
    if (!hostConfig) api.effectiveConfig().then(setHostConfig).catch(fail);
    if (!credentialStatus) api.credentialStatus().then(setCredentialStatus).catch(fail);
  }, [tab]);
  const limits = useTeamLimits();  // after the settings read above, so it reuses that reply

  const draftLocal: LocalProvider | null = draft && isLocal(draft.engine.provider) ? draft.engine.provider : null;
  const frontierProviders = engineOptions?.frontier_providers ?? DEFAULT_FRONTIER_PROVIDERS;
  const draftChoice = engineOptions?.engines.find((choice) => choice.value === (draft ? engineKey(draft.engine) : ""));
  const wanted: ModelProvider[] = !draft ? []
    : draftChoice?.model_field === "models"
      ? [...frontierProviders.map((p) => p.id), ...(draft.engine.fallback_model ? ["local"] : [])]
      : [draft.engine.provider];
  const wantedKey = wanted.join();
  useEffect(() => {
    wanted.filter((provider) => !models[provider]).forEach((provider) => {
      const keep = (reply: ModelsReply) => setModels((known) => ({ ...known, [provider]: reply }));
      api.models(provider).then(keep).catch((err) => keep({ models: [],
        error: `Vapula could not load the model list (${err instanceof Error ? err.message : String(err)}), so type the model name.` }));
    });
  }, [wantedKey, modelsAsked]);

  const begin = () => { setBusy(true); setError(null); setNotice(""); setWarnings([]); };

  const accept = ({ settings: saved, warnings: warned }: { settings: FleetSettings; warnings: string[] },
                  id: string | null, message: string) => {
    setSettings(saved); setFleet(saved.fleet); setTeam(saved.team ?? null); setNotice(message); setWarnings(warned);
    setDraft(id ? saved.agents.find((a) => a.id === id) ?? null : null);
    onSaved();
  };

  const saveAgent = (agent: AgentSettings) => {
    if (!settings || !engineOptions) return;
    const limit = agent.max_concurrent;
    if (typeof limit !== "number" || !Number.isInteger(limit) || limit < 1 || limit > 16) {
      setError({ field: at("max_concurrent"), message: "Concurrent job limit must be an integer between 1 and 16." });
      return;
    }
    if (!wholeIn(idleOf(agent), 0, 1440)) {
      setError({ field: at("idle_minutes"), message: "Stop when quiet for must be a whole number of minutes, 0 to 1440." });
      return;
    }
    const { max_runtime_minutes: _dropped, ...rest } = agent as AgentSettings & { max_runtime_minutes?: unknown };
    agent = { ...rest, idle_minutes: idleOf(agent) };
    begin();
    const exists = agent.id !== "" && settings.agents.some((a) => a.id === agent.id);
    const agents = exists ? settings.agents.map((a) => (a.id === agent.id ? agent : a)) : [...settings.agents, agent];
    api.saveSettings({ ...settings, agents }).then((reply) => {
      // A new agent's id is the server's; it is the active agent with this handle.
      const id = exists ? agent.id : reply.settings.agents.find((a) => !a.archived && a.handle === agent.handle)?.id ?? null;
      accept(reply, id, `Saved ${agent.name.trim()}`);
    }).catch(fail).finally(() => setBusy(false));
  };

  // Reorder the active agents (archived ones keep their slots) and save at once.
  const move = (from: number, to: number, dir: "up" | "down" | null = null) => {
    if (!settings || !engineOptions || busy || from === to) return;
    const slots = settings.agents.flatMap((a, i) => (a.archived ? [] : [i]));
    const order = settings.agents.filter((a) => !a.archived);
    if (to < 0 || to >= order.length) return;
    const moved = order[from].id;
    order.splice(to, 0, ...order.splice(from, 1));
    const agents = [...settings.agents];
    slots.forEach((slot, i) => { agents[slot] = order[i]; });
    begin();
    api.saveSettings({ ...settings, agents }).then((reply) => {
      if (dir) refocus.current = { id: moved, dir };
      setSettings(reply.settings); setNotice("Saved agent order"); setWarnings(reply.warnings); onSaved();
    }).catch(fail).finally(() => setBusy(false));
  };

  // The moved row sits elsewhere now; give focus to its same button, or the other if that end is reached.
  useEffect(() => {
    const target = refocus.current;
    if (!target || busy) return;
    refocus.current = null;
    const other = target.dir === "up" ? "down" : "up";
    const same = moveButtons.current[`${target.id}:${target.dir}`];
    (same?.getAttribute("aria-disabled") === "true" ? moveButtons.current[`${target.id}:${other}`] : same)?.focus();
  }, [settings, busy]);

  const saveFleet = (chosen?: FleetLimits, message = "Saved fleet settings") => {
    if (!settings || !fleet) return;
    begin();
    api.saveSettings({ ...settings, fleet: chosen ?? fleet })
      .then((reply) => accept(reply, draft?.id || null, message))
      .catch(fail).finally(() => setBusy(false));
  };

  const saveTeam = (chosen: Team) => {
    if (!settings) return;
    begin();
    api.saveSettings({ ...settings, team: chosen })
      .then((reply) => accept(reply, draft?.id || null, "Saved default team"))
      .catch(fail).finally(() => setBusy(false));
  };

  const deleteAgent = () => {
    if (!draft || !window.confirm(`Delete ${draft.name}? This cannot be undone.`)) return;
    const name = draft.name;
    begin();
    api.deleteAgent(draft.id).then(() => { load(null); setNotice(`Deleted ${name}`); onSaved(); })
      .catch(fail).finally(() => setBusy(false));
  };

  const choosePicture = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;
    cropToAvatar(file).then(setPicture).catch((err: Error) => setError({ field: "avatar", message: err.message }));
  };

  const usePicture = () => {
    if (!settings || !draft || !picture) return;
    const id = draft.id;
    begin();
    api.uploadAvatar(id, picture).then((reply) => {
      setSettings({ ...settings, version: reply.version,
        agents: settings.agents.map((a) => (a.id === id ? { ...a, avatar: reply.avatar } : a)) });
      setDraft({ ...draft, avatar: reply.avatar });
      setPicture(""); setNotice("Picture updated"); onSaved();
    }).catch(fail).finally(() => setBusy(false));
  };

  const select = (agent: AgentSettings) => {
    if (!engineOptions) return;
    setDraft(agent); setPicture(""); setError(null); setNotice(""); setWarnings([]);
  };

  if (!settings || !fleet) {
    return <main className="flex h-full items-center justify-center bg-(--surface-main) text-sm text-slate-400">
      {error ? <span role="alert" className="text-rose-300">{error.message}</span> : <span role="status">Loading settings…</span>}
    </main>;
  }

  const index = !draft ? -1 : draft.id === "" ? settings.agents.length : settings.agents.findIndex((a) => a.id === draft.id);
  const at = (name: string) => `agents.${index}.${name}`;
  const rendered = tab === "fleet" ? FLEET_FIELDS : tab === "team" ? TEAM_FIELDS : draft ? [...AGENT_FIELDS.map(at), "avatar"] : [];
  // A file from before the team has none until its first save; start from the server's default.
  const shownTeam = team ?? defaultTeam(contacts, limits.builders);
  const placed = error !== null && (rendered.includes(error.field) || (tab === "team" && error.field.startsWith("team.builders.")));
  const saved = draft?.id ? settings.agents.find((a) => a.id === draft.id) : undefined;
  const unsaved = draft !== null && (!saved || !sameAgent(saved, draft));
  const update = (change: Partial<AgentSettings>) => { if (draft) setDraft({ ...draft, ...change }); };
  const toggleMode = (mode: string, on: boolean) => {
    if (draft) update({ modes: MODES.map((m) => m.value).filter((m) => (m === mode ? on : draft.modes.includes(m))) });
  };
  const card = (agent: AgentSettings) =>
    <button key={agent.id} onClick={() => select(agent)} disabled={!engineOptions} aria-current={draft?.id === agent.id ? "true" : undefined}
      className={`flex w-full items-center gap-3 rounded-2xl px-3 py-2.5 text-left transition disabled:opacity-50 ${draft?.id === agent.id ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
      <AgentAvatar contact={face(agent)} size={36} />
      <span className="min-w-0">
        <span className="block truncate text-sm font-semibold text-slate-100">{agent.name}</span>
        <span className="block truncate text-xs text-slate-400">@{agent.handle} · {engineSummary(agent.engine, engineOptions)}</span>
      </span>
    </button>;
  const active = settings.agents.filter((a) => !a.archived);
  // "Add agent" uses the first engine offered by the backend.
  const localModel = active.find((a) => a.engine.provider === "local")?.engine.model ?? engineOptions?.default_models.local ?? "";
  const newChoice = engineOptions?.engines[0];
  const archived = settings.agents.filter((a) => a.archived);

  return <main className="flex h-full min-h-0 flex-col overflow-y-auto bg-(--surface-main)">
    <header className="flex flex-wrap items-center gap-3 border-b border-white/8 bg-(--surface-panel) px-5 py-4">
      <button onClick={onBack} aria-label="Back to conversations" className="rounded-lg p-2 text-slate-400 hover:bg-white/5"><ArrowLeft size={19} /></button>
      <h1 className="text-lg font-semibold tracking-tight text-white">Fleet settings</h1>
      <div role="tablist" aria-label="Settings sections" className="ml-auto flex flex-wrap gap-1 rounded-xl bg-white/5 p-1">
        {(Object.keys(TABS) as (keyof typeof TABS)[]).map((name) =>
          <button key={name} role="tab" aria-selected={tab === name} onClick={() => { setTab(name); setError(null); setNotice(""); setWarnings([]); }}
            className={`whitespace-nowrap rounded-lg px-3 py-1.5 text-xs font-medium ${tab === name ? "bg-violet-400 text-slate-950" : "text-slate-300 hover:bg-white/5"}`}>
            {TABS[name]}</button>)}
      </div>
    </header>
    <p className="border-b border-white/8 px-5 py-3 text-xs text-slate-400">
      Agent, fleet and default team changes save here for later work. They can also affect pending work in existing jobs. Provider sign-ins are under Providers. Host services and access are under Other configuration.
    </p>
    {conflict && <div role="alert" className="flex items-center gap-3 border-b border-amber-300/20 bg-amber-300/10 px-5 py-3 text-sm text-amber-200">
      <span className="flex-1">{CONFLICT}</span>
      <button onClick={() => load(draft?.id || null)} className={button}>Reload</button>
    </div>}
    {error && !placed && <div role="alert" className="border-b border-rose-300/20 bg-rose-300/10 px-5 py-3 text-sm text-rose-200">{error.message}</div>}
    {notice && <p role="status" className="px-5 pt-3 text-sm text-emerald-300">{notice}</p>}
    {warnings.map((w, i) => <p key={`${i}:${w}`} data-testid="warning" className="px-5 pt-1 text-sm text-amber-300">{w}</p>)}
    {tab === "agents" ? <div className="grid grid-cols-1 gap-5 p-5 lg:grid-cols-[18rem_minmax(0,1fr)]">
      <section aria-label="Agent list" className="space-y-1.5">
        {!engineOptions && <p role="alert" className="text-xs text-amber-300">Engine choices unavailable; update the controller to edit agents.</p>}
        {active.map((agent, i) => <div key={agent.id} role="group" aria-label={agent.name} draggable={!busy && !!engineOptions}
          onDragStart={(e) => { setDragging(i); e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", agent.id); }}
          onDragOver={(e) => { if (dragging !== null) e.preventDefault(); }}
          onDrop={(e) => { e.preventDefault(); if (dragging !== null) move(dragging, i); setDragging(null); }}
          onDragEnd={() => setDragging(null)}
          className={`flex items-center gap-1 ${dragging === i ? "opacity-50" : ""}`}>
          <span aria-hidden="true" title="Drag to reorder" className="cursor-grab text-slate-500"><GripVertical size={16} /></span>
          <div className="min-w-0 flex-1">{card(agent)}</div>
          {(["up", "down"] as const).map((dir) => {
            const off = dir === "up" ? i === 0 : i === active.length - 1;
            return <button key={dir} ref={(el) => { moveButtons.current[`${agent.id}:${dir}`] = el; }}
              aria-label={`Move ${agent.name} ${dir}`} title={`Move ${dir}`} aria-disabled={off || busy || !engineOptions}
              onClick={() => move(i, dir === "up" ? i - 1 : i + 1, dir)}
              className="rounded-lg p-1.5 text-slate-400 hover:bg-white/5 aria-disabled:opacity-30">
              {dir === "up" ? <ArrowUp size={15} /> : <ArrowDown size={15} />}</button>;
          })}
        </div>)}
        <button disabled={!newChoice} onClick={() => { if (newChoice && engineOptions) select(blankAgent(newChoice, active, engineOptions.default_models, engineOptions.default_max_concurrent)); }}
          className={`${button} mt-2 w-full justify-center`}><Plus size={15} />Add agent</button>
        {archived.length > 0 && <details className="mt-4">
          <summary className="cursor-pointer px-3 text-xs font-semibold uppercase tracking-[.14em] text-slate-500">Archived ({archived.length})</summary>
          <div className="mt-2 space-y-1.5">{archived.map(card)}</div>
        </details>}
      </section>
      {/* Fields scroll clear of the save row that stays in view while there are changes. */}
      {draft ? <section aria-label="Edit agent" className="max-w-xl space-y-4 [&_input]:scroll-mb-32 [&_select]:scroll-mb-32">
        <div className="flex items-center gap-4">
          <AgentAvatar contact={face(draft)} size={64} />
          {draft.id ? <div className="space-y-2">
            <label htmlFor="agent-picture" className={label}>Picture</label>
            <input id="agent-picture" type="file" accept="image/*" onChange={choosePicture} className="text-xs text-slate-400" />
            {picture && <div className="flex items-center gap-3">
              <img src={picture} alt="Picture preview" width={64} height={64} className="rounded-2xl ring-1 ring-white/10" />
              <button onClick={usePicture} disabled={busy} className={button}><Upload size={14} />Use picture</button>
            </div>}
            <FieldMessage error={error} field="avatar" name="avatar" />
          </div> : <p className="text-xs text-slate-400">Save the agent first, then add its picture.</p>}
        </div>
        <div>
          <label htmlFor="agent-name" className={label}>Name</label>
          <input id="agent-name" className={input} value={draft.name} maxLength={40} onChange={(e) => update({ name: e.target.value })} />
          <FieldMessage error={error} field={at("name")} name="name" />
        </div>
        <div>
          <label htmlFor="agent-handle" className={label}>Handle</label>
          <input id="agent-handle" className={input} value={draft.handle} maxLength={24}
            onChange={(e) => update({ handle: e.target.value.toLowerCase() })} />
          <FieldMessage error={error} field={at("handle")} name="handle" />
        </div>
        <div>
          <label htmlFor="agent-engine" className={label}>Engine</label>
          <select id="agent-engine" className={input} value={engineKey(draft.engine)} disabled={!engineOptions}
            onChange={(e) => {
              const choice = engineOptions?.engines.find((entry) => entry.value === e.target.value);
              if (choice && engineOptions) {
                const prevDefault = defaultMaxConcurrent(draft.engine.provider, engineOptions.default_max_concurrent);
                const nextLimit = draft.max_concurrent === undefined || draft.max_concurrent === prevDefault
                  ? defaultMaxConcurrent(choice.provider, engineOptions.default_max_concurrent)
                  : draft.max_concurrent;
                update({ engine: withEngine(draft.engine, choice, settings.agents, engineOptions.default_models), max_concurrent: nextLimit });
              }
            }}>
            {engineOptions?.engines.map((engine) => <option key={engine.value} value={engine.value}>{engine.label}</option>)}
          </select>
          <FieldMessage error={error} field={at("engine")} name="engine" />
        </div>
        {draftChoice?.model_field === "models" ? <>
          {frontierProviders.map((provider) =>
          <ModelField key={`${draft.id}:${provider.id}`} id={`agent-model-${provider.id}`}
            title={provider.required ? `${provider.label} model` : `${provider.label} model (optional)`}
            textLabel={`Custom model ID (${provider.id})`} value={draft.engine.models?.[provider.id] ?? ""} listing={models[provider.id]}
            optional={!provider.required} signedOut={signedOut(provider.id)} substitute={substituteFor(provider.id, draft.engine.models?.[provider.id])} providerLabel={provider.label}
            others={frontierProviders.filter((p) => p.id !== provider.id && (p.required || draft.engine.models?.[p.id])).map((p) => p.label)}
            error={<FieldMessage error={error} field={at(`engine.models.${provider.id}`)} name={`model-${provider.id}`} />}
            onChange={(value) => {
              const next: Record<string, string> = {
                claude: "", codex: "", ...draft.engine.models, [provider.id]: value,
              };
              if (!provider.required && !next[provider.id]) delete next[provider.id];
              update({ engine: { ...draft.engine, models: next } });
            }} />)}
          <label className="flex items-center gap-2 text-sm text-slate-200">
            <input type="checkbox" checked={Boolean(draft.engine.fallback_model)}
              onChange={(e) => update({ engine: { ...draft.engine,
                fallback_model: e.target.checked ? localModel : "" } })} />
            Use local fallback when frontier usage is full
          </label>
          {draft.engine.fallback_model && <ModelField key={`${draft.id}:fallback`} id="agent-model-fallback"
            title="Local fallback model" textLabel="Custom model ID (local fallback)"
            value={draft.engine.fallback_model} listing={models.local}
            error={<FieldMessage error={error} field={at("engine.fallback_model")} name="model-fallback" />}
            onChange={(value) => update({ engine: { ...draft.engine, fallback_model: value } })} />}
        </>
        : <ModelField key={`${draft.id}:${draft.engine.provider}`} id="agent-model" title="Model" textLabel="Custom model ID" value={draft.engine.model ?? ""}
            listing={models[draft.engine.provider as ModelProvider]} substitute={substituteFor(draft.engine.provider, draft.engine.model)} pinned signedOut={signedOut(draft.engine.provider)}
            providerLabel={frontierProviders.find((p) => p.id === draft.engine.provider)?.label}
            error={<FieldMessage error={error} field={at("engine.model")} name="model" />}
            onChange={(value) => update({ engine: { ...draft.engine, model: value } })} />}
        <div>
          <label htmlFor="agent-max-concurrent" className={label}>Concurrent job limit</label>
          <input id="agent-max-concurrent" type="number" min={1} max={16} required className={input}
            value={draft.max_concurrent ? draft.max_concurrent : ""}
            onChange={(e) => {
              const raw = e.target.value.trim();
              update({ max_concurrent: raw === "" ? 0 : Number(raw) });
            }} />
          <p className="mt-1 text-xs text-slate-500">Includes direct jobs, team work and publication reviews and repairs.</p>
          <FieldMessage error={error} field={at("max_concurrent")} name="max_concurrent" />
        </div>
        <div>
          <label htmlFor="agent-idle-minutes" className={label}>Stop when quiet for (minutes)</label>
          <input id="agent-idle-minutes" type="number" min={0} max={1440} required className={input}
            value={Number.isNaN(idleOf(draft)) ? "" : idleOf(draft)}
            onChange={(e) => update({ idle_minutes: e.target.value.trim() === "" ? Number.NaN : Number(e.target.value) })} />
          <p className="mt-1 text-xs text-slate-500">A job with no output or tool activity for this long is stopped as hung. 0 never stops a quiet job.</p>
          <FieldMessage error={error} field={at("idle_minutes")} name="idle_minutes" />
        </div>
        {!isLocal(draft.engine.provider) && <div>
          <label className="flex items-center gap-2 text-sm text-slate-200">
            <input type="checkbox" checked={Boolean(draft.past_usage_gate)}
              onChange={(e) => update({ past_usage_gate: e.target.checked })} />
            Allowed past the usage gate
          </label>
          <p className="mt-1 text-xs text-slate-500">Its jobs keep running above the fleet usage gate until the vendor refuses. A job can override this.</p>
          <FieldMessage error={error} field={at("past_usage_gate")} name="past_usage_gate" />
        </div>}
        <fieldset>
          <legend className={label}>Works on</legend>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-2">
            {MODES.map((mode) => <label key={mode.value} className="flex items-center gap-2 text-sm text-slate-200">
              <input type="checkbox" checked={draft.modes.includes(mode.value)} onChange={(e) => toggleMode(mode.value, e.target.checked)} />
              {mode.label}</label>)}
            {["claude", "codex", "antigravity"].includes(draft.engine.provider) &&
              <span className="self-center text-xs text-amber-300">only the local and frontier ticket tiers exist today</span>}
          </div>
          <FieldMessage error={error} field={at("modes")} name="modes" />
          <FieldMessage error={error} field={at("archived")} name="archived" />
        </fieldset>
        {/* While there are changes the save row stays in view at the bottom of the window. */}
        <div className={`flex flex-wrap items-center gap-2 pt-2 ${unsaved ? "sticky bottom-0 z-10 -mx-3 border-t border-white/20 bg-(--surface-card) px-3 pb-3 shadow-[0_-10px_20px_rgba(0,0,0,.5)]" : ""}`}>
          {unsaved && <p data-testid="agent-save-status" aria-live="polite" className="basis-full text-sm font-medium text-amber-200">Unsaved changes</p>}
          <button onClick={() => saveAgent(draft)} disabled={busy}
            className="rounded-xl bg-violet-400 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:opacity-50">Save agent</button>
          {draft.id && <button onClick={() => saveAgent({ ...draft, archived: !draft.archived })} disabled={busy} className={button}>
            <Archive size={14} />{draft.archived ? "Unarchive" : "Archive"}</button>}
          {draft.id && <button onClick={deleteAgent} disabled={busy} className={`${button} text-rose-200`}><Trash2 size={14} />Delete</button>}
        </div>
      </section> : <p className="text-sm text-slate-400">Choose an agent to edit it, or add one.</p>}
    </div> : tab === "team" ? <section aria-label="Default team" className="max-w-xl space-y-4 p-5">
      <p className="text-sm text-slate-400">New team jobs start with this team; each job can change its own.</p>
      <TeamForm agents={contacts} value={shownTeam} onChange={setTeam} error={error} limits={limits} />
      <button onClick={() => saveTeam(shownTeam)} disabled={busy}
        className="rounded-xl bg-violet-400 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:opacity-50">Save default team</button>
    </section> : tab === "providers" ? <ProviderSignIns rows={signIns} onChanged={loadSignIns} onAuthLost={onAuthLost} />
    : tab === "record" ? <TrackRecordPanel onError={fail} /> : tab === "other" ? <section aria-label="Other configuration" className="max-w-7xl space-y-3 p-5 text-sm text-slate-300">
      <div className="flex flex-wrap items-center gap-3">
        <p className="flex-1">How Vapula is set up on its host, in plain words. Most of it never needs changing.</p>
        <button type="button" onClick={reloadOther} disabled={busy}
          className="rounded-xl border border-white/20 px-3 py-1.5 text-xs font-semibold text-white hover:border-violet-300/50 disabled:opacity-50">
          Reload
        </button>
      </div>
      {hostConfig && ownerConfig ? <OtherConfigOverview host={hostConfig} owner={ownerConfig} credentials={credentialStatus}
        agents={contacts.filter((c) => !c.archived)}
        settingsAgents={settings.agents} order={fleet.fallback_order?.length ? fleet.fallback_order : DEFAULT_ORDER}
        onOpenTab={(name) => { setTab(name); setNotice(""); }} /> : <p role="status">Loading…</p>}
      <ScannerTrustSettings key={settings.version} fleet={fleet} busy={busy}
        onSave={(updated) => saveFleet(updated, "Saved repository rules")} />
      {credentialStatus && <CredentialSettings status={credentialStatus} onStatus={setCredentialStatus} />}
      {hostConfig && ownerConfig && <TechnicalDetails host={hostConfig} owner={ownerConfig} />}
    </section> : <section aria-label="Fleet limits" className="max-w-xl space-y-4 p-5">
      <p className="text-sm text-slate-400">These settings take effect without a restart. Later worker launches and capacity decisions use them, in jobs already running too.</p>
      <div>
        <label htmlFor="fleet-threshold" className={label}>Usage threshold (%)</label>
        <input id="fleet-threshold" type="number" min={1} max={100} className={input} value={fleet.usage_threshold}
          onChange={(e) => setFleet({ ...fleet, usage_threshold: Number(e.target.value) })} />
        <FieldMessage error={error} field="fleet.usage_threshold" name="usage_threshold" />
      </div>
      <div>
        <label htmlFor="fleet-endpoint" className={label}>Local endpoint</label>
        <input id="fleet-endpoint" className={input} value={fleet.local_endpoint}
          onChange={(e) => setFleet({ ...fleet, local_endpoint: e.target.value })} />
        <FieldMessage error={error} field="fleet.local_endpoint" name="local_endpoint" />
      </div>
      <ReviewerSettings fleet={fleet} saved={settings.fleet} agents={settings.agents} defaults={reviewDefaults} error={error}
        busy={busy} onChange={setFleet} onSave={() => saveFleet()} />
      <div className="space-y-3 rounded-2xl border border-white/10 bg-white/[0.02] p-4">
        <div className="flex items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-semibold text-white">Frontier CLI providers</h3>
            <p className="text-xs text-slate-400">Add CLI-spawnable frontier providers (e.g. Qwen, Grok). Once saved, they appear in Auto · frontier and single-provider agent engines with auto-detected models.</p>
          </div>
          <button type="button" onClick={() => setFleet({
            ...fleet, cli_providers: [...(fleet.cli_providers ?? []), { id: "", label: "", command: "", models_command: "", default_model: "", auth_dir: "" }],
          })} className={button}><Plus size={14} />Add CLI provider</button>
        </div>
        {(fleet.cli_providers ?? []).map((provider: CliProvider, index: number) => {
          const patch = (next: Partial<CliProvider>) => {
            const list = [...(fleet.cli_providers ?? [])];
            list[index] = { ...list[index], ...next };
            setFleet({ ...fleet, cli_providers: list });
          };
          const remove = () => setFleet({
            ...fleet, cli_providers: (fleet.cli_providers ?? []).filter((_, i) => i !== index),
          });
          return <div key={index} className="space-y-2 rounded-xl border border-white/10 p-3">
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className={label}>Provider ID</label>
                <input className={input} placeholder="qwen" value={provider.id}
                  onChange={(e) => patch({ id: e.target.value.toLowerCase() })} />
                <FieldMessage error={error} field={`fleet.cli_providers.${index}.id`} name={`cli-id-${index}`} />
              </div>
              <div>
                <label className={label}>Display label</label>
                <input className={input} placeholder="Qwen CLI" value={provider.label}
                  onChange={(e) => patch({ label: e.target.value })} />
                <FieldMessage error={error} field={`fleet.cli_providers.${index}.label`} name={`cli-label-${index}`} />
              </div>
            </div>
            <div>
              <label className={label}>CLI command</label>
              <input className={input} placeholder="qwen -p {prompt} --model {model}" value={provider.command}
                onChange={(e) => patch({ command: e.target.value })} />
              <FieldMessage error={error} field={`fleet.cli_providers.${index}.command`} name={`cli-command-${index}`} />
            </div>
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className={label}>Models command (optional)</label>
                <input className={input} placeholder="qwen models" value={provider.models_command ?? ""}
                  onChange={(e) => patch({ models_command: e.target.value })} />
              </div>
              <div>
                <label className={label}>Default model (optional)</label>
                <input className={input} placeholder="example-model" value={provider.default_model ?? ""}
                  onChange={(e) => patch({ default_model: e.target.value })} />
              </div>
            </div>
            <div className="flex items-end gap-2">
              <div className="flex-1">
                <label className={label}>Auth directory (optional)</label>
                <input className={input} placeholder="~/.qwen" value={provider.auth_dir ?? ""}
                  onChange={(e) => patch({ auth_dir: e.target.value })} />
              </div>
              <button type="button" onClick={remove} className={`${button} text-rose-200`}><Trash2 size={14} />Remove</button>
            </div>
          </div>;
        })}
        <FieldMessage error={error} field="fleet.cli_providers" name="cli_providers" />
      </div>
      {/* Its own block (vap-f4r8); other Fleet sections go above it. */}
      <fieldset aria-label="Usage drill" className="space-y-1.5 rounded-2xl border border-white/10 p-4">
        <legend className="px-1 text-sm font-semibold text-white">Usage drill (practice runs)</legend>
        <p className="text-xs text-slate-400">For a practice run: Vapula treats the providers ticked here as out of usage, so jobs move on as they would for real. Leave all unticked normally.</p>
        {[["claude", "Claude"], ["antigravity", "Gemini"], ["codex", "Codex"]].map(([id, name]) => {
          const drilled = fleet.drill_frontier_out ?? [];
          const on = drilled.includes(id) || drilled.includes("*");
          return <label key={id} className="mr-4 inline-flex items-center gap-2 text-sm text-slate-200">
            <input type="checkbox" checked={on} onChange={(e) => {
              const rest = (drilled.includes("*") ? ["claude", "antigravity", "codex"] : drilled).filter((p) => p !== id);
              const next = e.target.checked ? [...rest, id] : rest;
              setFleet({ ...fleet, drill_frontier_out: next.length ? next : undefined });
            }} />{name}</label>;
        })}
        <FieldMessage error={error} field="fleet.drill_frontier_out" name="drill_frontier_out" />
      </fieldset>
      <RepairSettings fleet={fleet} agents={settings.agents} error={error} input={input} label={label} onChange={setFleet} />
      <button onClick={() => saveFleet()} disabled={busy}
        className="rounded-xl bg-violet-400 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:opacity-50">Save fleet settings</button>
    </section>}
  </main>;
}
