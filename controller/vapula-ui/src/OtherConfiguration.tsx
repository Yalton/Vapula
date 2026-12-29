import { AgentSettings, ApiClientAccess, ConfigValue, CredentialStatus, EffectiveConfig, OperatorConfigReply } from "./api";

// The Other configuration tab in plain words (vap-f4r8): what needs the owner first, then each
// group with a plain name, what it is and whether the owner ever needs to touch it. Variable
// names, file paths and limits sit behind one closed Technical details section. Secrets are
// never shown, only whether they are set.

/** Where a setting is changed, said the same way everywhere on the page. */
export type ChangeWhere = "never" | "credentials" | "agents" | "fleet" | "deploy";

type Label = { name: string; what: string; change: ChangeWhere };

/** Plain names for what vapulad reports (GET /api/v1/config/effective). Keys not listed here
 * still read as words (readableKey), never as the raw key. */
export const PLAIN: Record<string, Label> = {
  listen_addr: { name: "Page address", what: "Where this page and the API answer.", change: "never" },
  public_url: { name: "Public address", what: "The address used in links Vapula sends; empty uses the page address.", change: "deploy" },
  forge_url: { name: "Code forge", what: "Where repositories, pull requests and checks live.", change: "never" },
  forge_token: { name: "Fleet forge sign-in", what: "Lets jobs push branches, open pull requests and read checks.", change: "credentials" },
  github_token: { name: "GitHub sign-in", what: "Only needed for repositories on GitHub.", change: "deploy" },
  model_base_url: { name: "Local model server", what: "Where local-model jobs send their requests.", change: "deploy" },
  model_id: { name: "Local model", what: "The model local-model jobs use unless an agent names another.", change: "agents" },
  model_api_key: { name: "Local model server key", what: "The key for the local model server.", change: "deploy" },
  worker_image: { name: "Worker image", what: "The container each job runs in.", change: "never" },
  catalog_listen: { name: "Tool catalog", what: "Where jobs reach their shared tools.", change: "never" },
  require_auth: { name: "Password required", what: "Whether this page and the API ask for a sign-in.", change: "never" },
  settings_file: { name: "Agent settings file", what: "Where the Agents, Fleet and Default team tabs save.", change: "never" },
  drill_frontier_out: { name: "Usage drill", what: "Treats frontier providers as out of usage, for a practice run.", change: "fleet" },
  "limits.lease_ttl": { name: "Job claim time", what: "How long a started job holds its claim.", change: "deploy" },
  "limits.max_batch": { name: "Jobs started per round", what: "Most jobs the scheduler starts at once.", change: "deploy" },
  "limits.max_launch_failures": { name: "Failed starts before you hear", what: "Failed worker starts before the job comes to you.", change: "deploy" },
  "limits.max_infra_requeues": { name: "Retries when a server stays down", what: "Times a job waits for a model server or forge before you hear.", change: "deploy" },
  "limits.model_retry_window": { name: "Local model retry time", what: "How long a turn retries a failing model server.", change: "deploy" },
  "limits.frontier_retry_window": { name: "Provider retry time", what: "How long a turn retries a failing provider before moving on.", change: "deploy" },
  "limits.max_repairs": { name: "Fix rounds for failing checks", what: "Rounds an agent gets to fix a failing verify command.", change: "deploy" },
  "limits.idle_timeout": { name: "Idle worker stop", what: "Stops a worker idle this long; an agent can set its own on the Agents tab.", change: "agents" },
  "limits.ci_poll_interval": { name: "Check polling", what: "How often a pull request's checks are read.", change: "deploy" },
  "limits.ci_wait_timeout": { name: "Wait for checks", what: "How long a job waits for a pull request's checks.", change: "deploy" },
  "limits.max_rebases": { name: "Rebases after a conflict", what: "Times a pull request is rebased after a merge conflict.", change: "deploy" },
  "limits.max_ci_repairs": { name: "Fix rounds for failing CI", what: "Rounds an agent gets to fix a pull request whose CI failed.", change: "deploy" },
  "limits.max_review_repairs": { name: "Fix rounds after review", what: "Rounds an agent gets to fix what the reviewer asked for.", change: "deploy" },
  "limits.forge_retry_window": { name: "Forge retry time", what: "How long a job retries a forge that is down.", change: "deploy" },
  "limits.checkin_interval": { name: "Check-in interval", what: "How often a running job's record says what its agent did.", change: "deploy" },
  "limits.publish_retry_window": { name: "Publish retry time", what: "How long publishing finished work is retried.", change: "deploy" },
};

/** A key no label names, as words: "limits.max_batch" reads "Max batch". */
export function readableKey(key: string) {
  const words = key.replace(/^(limits|agents)\./, "").replace(/[._-]+/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : "Unnamed setting";
}

export const labelOf = (key: string): Label => PLAIN[key] ?? { name: readableKey(key), what: "", change: "deploy" };

const SECRET = /(token|key|password|secret)$/i;
/** A secret's value as the page may show it: only set or not set. */
export const shownValue = (v: ConfigValue) => SECRET.test(v.key) && v.value !== "set" && v.value !== "not set"
  ? (v.value ? "set" : "not set") : v.value;

/** The names used for the same thing here and under Passwords and sign-ins. */
export const NAMES = {
  credentials: "Passwords and sign-ins",
  password: "Owner password",
  forge: "Fleet forge sign-in",
  ownerForge: "Owner forge sign-in",
  clients: "Programs that use Vapula",
  principals: "Agent sessions",
} as const;

const CHANGE_TEXT: Record<ChangeWhere, string> = {
  never: "You never need to change this.",
  credentials: `Change it under ${NAMES.credentials}, below.`,
  agents: "Change it on the Agents tab.",
  fleet: "Change it on the Fleet tab.",
  deploy: "Not changed from this page yet; the defaults suit normal use.",
};

const PROVIDER: Record<string, string> = { claude: "Claude", codex: "Codex", antigravity: "Gemini", local: "the local model" };

const byKey = (values: ConfigValue[]) => Object.fromEntries(values.map((v) => [v.key, v]));

/** One thing that needs the owner; key ties it to the row that shows it. */
export type Problem = { key: string; text: string };

/** What needs the owner now, worst first, in plain sentences. */
export function problems(host: EffectiveConfig, owner: OperatorConfigReply, credentials: CredentialStatus | null): Problem[] {
  const s = byKey(host.service);
  const out: Problem[] = [];
  if (s.require_auth?.value === "false") out.push({ key: "require_auth", text: `${labelOf("require_auth").name} is off, so anyone who can reach this page can use it.` });
  if (!owner.password_configured) out.push({ key: "password", text: `${NAMES.password} is not set. Set it under ${NAMES.credentials}, below.` });
  if (s.forge_token && shownValue(s.forge_token) !== "set")
    out.push({ key: "forge_token", text: `${NAMES.forge} is not set, so jobs cannot open pull requests. Set it under ${NAMES.credentials}, below.` });
  const drill = s.drill_frontier_out?.value;
  if (drill === "unreadable") out.push({ key: "drill_frontier_out", text: `${labelOf("drill_frontier_out").name} is unknown: Vapula cannot read its agent settings file, so saved settings may not apply.` });
  else if (drill && drill !== "off") {
    const names = drill.replace(/^on:\s*/, "").split(",").map((p) => p.trim()).filter(Boolean)
      .map((p) => p === "*" ? "every frontier provider" : PROVIDER[p] ?? p);
    out.push({ key: "drill_frontier_out", text: `${labelOf("drill_frontier_out").name} is on: Vapula treats ${names.join(", ")} as out of usage. Turn it off on the Fleet tab.` });
  }
  if (credentials?.pending_restart) out.push({ key: "pending_restart", text: "Access changes are saved but Vapula has not restarted to load them yet." });
  return out;
}

type AgentRow = { runtime: string; provider: string; model: string; most: string };

const RUNTIME: Record<string, string> = { "claude-code": "Claude Code", opencode: "OpenCode", antigravity: "Antigravity" };

function agentRows(values: ConfigValue[]): Map<string, AgentRow> {
  const rows = new Map<string, AgentRow>();
  for (const v of values) {
    const m = /^agents\.(.+)\.(runtime|max_concurrent)$/.exec(v.key);
    if (!m) continue;
    const row = rows.get(m[1]) ?? { runtime: "", provider: "", model: "", most: "" };
    if (m[2] === "runtime") [row.runtime = "", row.provider = "", row.model = ""] = v.value.split(" / ").map((x) => x.trim());
    else row.most = v.value;
    rows.set(m[1], row);
  }
  return rows;
}

/** fine: set up and working; attention: listed under Needs your attention; neutral: optional or not in use. */
type Tone = "fine" | "attention" | "neutral";
const TONE: Record<Tone, string> = {
  fine: "bg-emerald-400/15 text-emerald-200",
  attention: "bg-amber-400/20 text-amber-100",
  neutral: "bg-white/8 text-slate-300",
};

function Row({ name, value, what, change, tone }: { name: string; value: string; what: string; change: ChangeWhere; tone: Tone }) {
  return <li className="py-1.5" data-tone={tone}>
    <div className="flex items-start gap-2">
      <span className="min-w-0 font-medium text-slate-100">{name}</span>
      <span className={`mt-0.5 shrink-0 whitespace-nowrap rounded-full px-2 py-0.5 text-[11px] font-medium ${TONE[tone]}`}>{value}</span>
    </div>
    <p className="text-xs text-slate-400">{what} {CHANGE_TEXT[change]}</p>
  </li>;
}

function Group({ title, children }: { title: string; children: React.ReactNode }) {
  return <section aria-label={title} className="rounded-2xl border border-white/10 px-4 py-3">
    <h2 className="text-sm font-semibold text-white">{title}</h2>
    <ul className="divide-y divide-white/5">{children}</ul>
  </section>;
}

const count = (n: number, one: string, many: string) => n === 1 ? `1 ${one}` : `${n} ${many}`;

/** An agent as the sidebar lists it. */
export type OverviewAgent = { id: string; handle?: string; name: string; engine?: string };

/** The provider order a picking agent moves through when fleet.fallback_order is unset
 * (harnesses.DefaultProviderOrder). */
export const DEFAULT_ORDER = ["claude", "antigravity", "codex", "local"];

const either = (names: string[]) => names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} or ${names[names.length - 1]}`;

/** What an agent runs, from its saved settings: an agent on Auto picks from its providers in
 * the fleet's order; a pinned one says what it runs after routing (routed, when known). */
export function agentRuns(agent: AgentSettings | undefined, routed: AgentRow | undefined, order: string[], fallback?: string): string {
  const most = agent?.max_concurrent ? String(agent.max_concurrent) : routed?.most;
  const limit = most ? `, up to ${count(Number(most), "job", "jobs")} at once` : "";
  const e = agent?.engine;
  if (e && (!e.runtime || e.runtime === "auto" || e.provider === "frontier")) {
    const picks = order.filter((p) => p !== "local" && e.models?.[p]?.trim()).map((p) => `${PROVIDER[p] ?? p} (${e.models![p]})`);
    const local = e.fallback_model ? `, then the local model (${e.fallback_model})` : "";
    return picks.length ? `picks ${either(picks)}, whichever has usage left${local}${limit}`
      : `runs on the local model${e.fallback_model ? ` (${e.fallback_model})` : ""}${limit}`;
  }
  if (routed) return `runs ${RUNTIME[routed.runtime] ?? routed.runtime} on ${PROVIDER[routed.provider] ?? routed.provider}${routed.model ? ` (${routed.model})` : ""}${limit}`;
  if (e) return `runs ${RUNTIME[e.runtime] ?? e.runtime} on ${PROVIDER[e.provider] ?? e.provider}${e.model ? ` (${e.model})` : ""}${limit}`;
  return fallback ? `runs ${fallback}` : "is set up";
}

/** The overview: problems first, then each group in plain words. */
export function OtherConfigOverview({ host, owner, credentials, agents, settingsAgents, order, onOpenTab }: {
  host: EffectiveConfig; owner: OperatorConfigReply; credentials: CredentialStatus | null; agents: OverviewAgent[];
  settingsAgents: AgentSettings[]; order: string[];
  onOpenTab: (tab: "agents" | "fleet") => void;
}) {
  const s = byKey(host.service);
  const issues = problems(host, owner, credentials);
  const flagged = new Set(issues.map((p) => p.key));
  const tone = (key: string, fine: boolean): Tone => flagged.has(key) ? "attention" : fine ? "fine" : "neutral";
  const clients = owner.config.api_clients;
  const asOwner = clients.filter((c) => c.owner).length;
  const principals = owner.config.coordination.principals;
  const routed = agentRows(host.agents);
  const changedLimits = host.limits.filter((v) => v.source !== "default").length;
  const secret = (key: string) => s[key] ? shownValue(s[key]) === "set" : false;
  const drill = s.drill_frontier_out?.value ?? "off";
  const forgeSet = !!s.forge_url?.value;
  return <div className="space-y-3">
    {issues.length ? <div role="alert" aria-label="Needs your attention" className="rounded-2xl border border-amber-300/30 bg-amber-400/10 px-4 py-2.5">
      <h2 className="text-sm font-semibold text-amber-100">Needs your attention</h2>
      <ul className="mt-0.5 list-disc space-y-0.5 pl-5 text-sm text-amber-100">{issues.map((p) => <li key={p.key}>{p.text}</li>)}</ul>
    </div> : <p role="status" aria-label="Needs your attention" className="rounded-2xl border border-emerald-300/25 bg-emerald-400/10 px-4 py-2 text-sm text-emerald-100">
      Nothing here needs your attention.</p>}
    <div className="grid items-start gap-3 md:grid-cols-2 xl:grid-cols-4">
      <Group title="Connections">
        <Row name={labelOf("forge_url").name} value={forgeSet ? "set up" : "not set up"} tone={tone("forge_url", forgeSet)}
          what={labelOf("forge_url").what} change="never" />
        <Row name={NAMES.forge} value={secret("forge_token") ? "set" : "not set"} tone={tone("forge_token", secret("forge_token"))}
          what={labelOf("forge_token").what} change="credentials" />
        <Row name={labelOf("model_id").name} value={s.model_id?.value || "none"} tone={tone("model_id", !!s.model_id?.value)}
          what={labelOf("model_id").what} change="agents" />
        <Row name={labelOf("github_token").name} value={secret("github_token") ? "set" : "not used"} tone={tone("github_token", secret("github_token"))}
          what={labelOf("github_token").what} change="deploy" />
      </Group>
      <Group title="Sign-in and access">
        <Row name={NAMES.password} value={owner.password_configured ? "set" : "not set"} tone={tone("password", owner.password_configured)}
          what="The password for this page." change="credentials" />
        <Row name={NAMES.clients} value={clients.length ? `${count(clients.length, "program", "programs")}${asOwner ? `, ${asOwner} acting as you` : ""}` : "none yet"}
          tone={tone("clients", clients.length > 0)} what="Other tools that send Vapula work." change="credentials" />
        <Row name={NAMES.principals} value={owner.config.coordination.enabled ? `on, ${count(principals.length, "session", "sessions")}` : "off"}
          tone={tone("principals", owner.config.coordination.enabled)} what="Coding sessions that hand tasks to each other through Vapula." change="credentials" />
      </Group>
      <Group title="Agents">
        {agents.length ? agents.map((a) => {
          const r = routed.get(a.id) ?? (a.handle ? routed.get(a.handle) : undefined);
          const saved = settingsAgents.find((x) => x.id === a.id || (!!a.handle && x.handle === a.handle));
          const runs = agentRuns(saved, r, order, a.engine);
          return <li key={a.id} className="py-1.5 text-xs text-slate-300"><span className="font-medium text-slate-100">{a.name}</span> {runs}.</li>;
        }) : <li className="py-1.5 text-xs text-slate-400">No agents yet.</li>}
        <li className="pt-2"><button type="button" onClick={() => onOpenTab("agents")}
          className="rounded-lg border border-white/15 px-2.5 py-1 text-xs font-medium text-slate-200 hover:bg-white/5">Change agents</button></li>
      </Group>
      <Group title="This service">
        <Row name={labelOf("require_auth").name} value={s.require_auth?.value === "false" ? "no" : "yes"} tone={tone("require_auth", s.require_auth?.value !== "false")}
          what={labelOf("require_auth").what} change="never" />
        <Row name={labelOf("drill_frontier_out").name} value={drill === "off" ? "off" : drill === "unreadable" ? "unknown" : "on"}
          tone={tone("drill_frontier_out", false)} what={labelOf("drill_frontier_out").what} change="fleet" />
        <Row name="Job limits" value={changedLimits ? `${changedLimits} changed` : "the defaults"} tone="neutral"
          what="Built-in retry and wait limits for jobs." change="deploy" />
      </Group>
    </div>
  </div>;
}

function Table({ label, values }: { label: string; values: ConfigValue[] }) {
  return <dl aria-label={label} className="grid gap-x-4 gap-y-1.5 text-xs sm:grid-cols-[minmax(11rem,auto)_1fr]">
    {values.map((v) => <div key={v.key} className="contents">
      <dt className="text-slate-300">{labelOf(v.key).name} <code className="block text-slate-500">{v.key}</code></dt>
      <dd className="min-w-0 break-words text-slate-100">{shownValue(v) || <span className="text-slate-500">empty</span>}
        <span className="ml-2 text-slate-500">({v.source})</span>
        {v.note && <span className="block text-slate-400">{v.note}</span>}</dd>
    </div>)}
  </dl>;
}

const list = (values: string[], none: string) => values.length ? values.join(", ") : none;
const MAY: [keyof ApiClientAccess, string][] = [["may_submit_jobs", "submit jobs"], ["may_create_repo", "create repositories"],
  ["may_hand_off_projects", "hand off projects"], ["may_run_compute", "run compute"], ["may_manage_compute", "manage compute"],
  ["may_write_beads", "write beads"]];

/** Everything technical, in one section that starts closed. */
export function TechnicalDetails({ host, owner }: { host: EffectiveConfig; owner: OperatorConfigReply }) {
  return <details className="rounded-2xl border border-white/10 px-4 py-3 text-sm text-slate-300">
    <summary className="cursor-pointer font-semibold text-white">Technical details</summary>
    <div className="mt-3 space-y-4">
      <p className="text-xs text-slate-400">What Vapula started with and where each value came from. Values from its environment file
        change through the deploy and a restart; access from <code>{owner.source || "config.json"}</code> is read when Vapula starts.
        Secrets show only as set or not set. The forge tokens are read from the files named by <code>VAPULA_FORGE_TOKEN_FILE</code> and
        {" "}<code>VAPULA_OWNER_FORGE_TOKEN_FILE</code>. On the host, <code>vapula password</code>, <code>vapula client-token</code> and <code>vapula forge-token</code>{" "}
        make the same changes as {NAMES.credentials}; there, programs are API clients and agent sessions are coordination principals.
        The full list is in <code>controller/README.md</code>.</p>
      <div><h3 className="mb-1 text-xs font-medium text-white">Service</h3><Table label="Service values" values={host.service} /></div>
      <div><h3 className="mb-1 text-xs font-medium text-white">Job limits</h3><Table label="Job limit values" values={host.limits} /></div>
      <div><h3 className="mb-1 text-xs font-medium text-white">Agents</h3><Table label="Agent values" values={host.agents} /></div>
      <div><h3 className="mb-1 text-xs font-medium text-white">{NAMES.clients}</h3>
        {owner.config.api_clients.length === 0 && <p className="text-xs text-slate-400">None.</p>}
        <ul aria-label="API clients" className="space-y-1 text-xs">{owner.config.api_clients.map((c) => <li key={c.name}>
          <span className="font-medium text-slate-100">{c.name}</span>{" "}
          <span className="text-slate-400">{c.owner ? "acts as the owner" : `agents ${list(c.contacts, "any")} · repositories ${list(c.repos, "none")} · may ${list(MAY.filter(([k]) => c[k]).map(([, t]) => t), "nothing")}${c.max_open_jobs ? ` · up to ${c.max_open_jobs} open jobs` : ""}`}</span>
        </li>)}</ul></div>
      <div><h3 className="mb-1 text-xs font-medium text-white">{NAMES.principals}</h3>
        {owner.config.coordination.principals.length === 0 && <p className="text-xs text-slate-400">None.</p>}
        <ul aria-label="Coordination principals" className="space-y-1 text-xs">{owner.config.coordination.principals.map((p) => <li key={p.id}>
          <span className="font-medium text-slate-100">{p.id}</span>{" "}
          <span className="text-slate-400">scopes {list(p.scopes, "none")} · repositories {list(p.repos, "any")}{p.beads_actor ? ` · beads as ${p.beads_actor}` : ""}</span>
        </li>)}</ul></div>
    </div>
  </details>;
}
