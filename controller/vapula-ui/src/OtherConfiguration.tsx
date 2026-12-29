import { ApiClientAccess, ConfigValue, CredentialStatus, EffectiveConfig, OperatorConfigReply } from "./api";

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

const CHANGE_TEXT: Record<ChangeWhere, string> = {
  never: "You never need to change this.",
  credentials: "Change it under Credentials, below.",
  agents: "Change it on the Agents tab.",
  fleet: "Change it on the Fleet tab.",
  deploy: "Not changed from this page yet; the defaults suit normal use.",
};

const PROVIDER: Record<string, string> = { claude: "Claude", codex: "Codex", antigravity: "Gemini", local: "the local model" };

const byKey = (values: ConfigValue[]) => Object.fromEntries(values.map((v) => [v.key, v]));

/** What needs the owner now, worst first, in plain sentences. */
export function problems(host: EffectiveConfig, owner: OperatorConfigReply, credentials: CredentialStatus | null): string[] {
  const s = byKey(host.service);
  const out: string[] = [];
  if (s.require_auth?.value === "false") out.push("This page does not ask for a password, so anyone who can reach it can use it.");
  if (!owner.password_configured) out.push("No owner password is set. Set one under Credentials, below.");
  if (s.forge_token && shownValue(s.forge_token) !== "set") out.push("The fleet has no forge sign-in, so jobs cannot open pull requests. Set it under Credentials, below.");
  const drill = s.drill_frontier_out?.value;
  if (drill === "unreadable") out.push("Vapula cannot read its agent settings file, so saved settings may not apply.");
  else if (drill && drill !== "off") {
    const names = drill.replace(/^on:\s*/, "").split(",").map((p) => p.trim()).filter(Boolean)
      .map((p) => p === "*" ? "every frontier provider" : PROVIDER[p] ?? p);
    out.push(`A usage drill is on: Vapula treats ${names.join(", ")} as out of usage. Turn it off on the Fleet tab.`);
  }
  if (credentials?.pending_restart) out.push("Access changes are saved but Vapula has not restarted to load them yet.");
  return out;
}

type AgentRow = { id: string; runtime: string; provider: string; model: string; most: string };

const RUNTIME: Record<string, string> = { "claude-code": "Claude Code", opencode: "OpenCode", antigravity: "Antigravity" };

function agentRows(values: ConfigValue[]): AgentRow[] {
  const rows = new Map<string, AgentRow>();
  for (const v of values) {
    const m = /^agents\.(.+)\.(runtime|max_concurrent)$/.exec(v.key);
    if (!m) continue;
    const row = rows.get(m[1]) ?? { id: m[1], runtime: "", provider: "", model: "", most: "" };
    if (m[2] === "runtime") [row.runtime = "", row.provider = "", row.model = ""] = v.value.split(" / ").map((x) => x.trim());
    else row.most = v.value;
    rows.set(m[1], row);
  }
  return [...rows.values()];
}

function Row({ name, value, what, change, ok }: { name: string; value: string; what: string; change: ChangeWhere; ok?: boolean }) {
  return <li className="py-1.5">
    <div className="flex flex-wrap items-baseline gap-x-2">
      <span className="font-medium text-slate-100">{name}</span>
      <span className={`text-xs ${ok === false ? "text-amber-200" : "text-slate-300"}`}>{value}</span>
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

const plainValue = (key: string, v: ConfigValue | undefined) => {
  if (!v) return "not reported";
  const value = shownValue(v);
  if (key === "forge_url" && value) { try { return new URL(value).host; } catch { return "set up"; } }
  if (key === "require_auth") return value === "true" ? "yes" : "no";
  if (key === "drill_frontier_out") return value === "off" || !value ? "off" : value === "unreadable" ? "unknown" : "on";
  return value || "not set";
};

const can = (c: ApiClientAccess) => c.owner || c.may_submit_jobs || c.may_run_compute || c.may_write_beads;

/** The overview: problems first, then each group in plain words. */
export function OtherConfigOverview({ host, owner, credentials, nameOf, onOpenTab }: {
  host: EffectiveConfig; owner: OperatorConfigReply; credentials: CredentialStatus | null; nameOf: (id: string) => string;
  onOpenTab: (tab: "agents" | "fleet") => void;
}) {
  const s = byKey(host.service);
  const issues = problems(host, owner, credentials);
  const clients = owner.config.api_clients;
  const asOwner = clients.filter((c) => c.owner).length;
  const principals = owner.config.coordination.principals;
  const agents = agentRows(host.agents);
  const changedLimits = host.limits.filter((v) => v.source !== "default").length;
  const service = (key: string) => {
    const label = labelOf(key);
    return <Row key={key} name={label.name} value={plainValue(key, s[key])} what={label.what} change={label.change}
      ok={SECRET.test(key) && s[key] ? shownValue(s[key]) === "set" : undefined} />;
  };
  return <div className="space-y-3">
    {issues.length ? <div role="alert" aria-label="Needs your attention" className="rounded-2xl border border-amber-300/30 bg-amber-400/10 px-4 py-3">
      <h2 className="text-sm font-semibold text-amber-100">Needs your attention</h2>
      <ul className="mt-1 list-disc space-y-0.5 pl-5 text-sm text-amber-100">{issues.map((p) => <li key={p}>{p}</li>)}</ul>
    </div> : <p role="status" aria-label="Needs your attention" className="rounded-2xl border border-emerald-300/25 bg-emerald-400/10 px-4 py-2 text-sm text-emerald-100">
      Nothing here needs your attention.</p>}
    <div className="grid gap-3 lg:grid-cols-2">
      <Group title="Connections">
        {service("forge_url")}{service("forge_token")}{service("model_id")}{service("github_token")}
      </Group>
      <Group title="Sign-in and access">
        <Row name="Owner password" value={owner.password_configured ? "set" : "not set"} ok={owner.password_configured}
          what="The password for this page." change="credentials" />
        <Row name="Programs that use Vapula" value={`${clients.length}${asOwner ? `, ${asOwner} acting as you` : ""}`}
          what={`Other tools that send Vapula work${clients.some((c) => !can(c)) ? "; some may only read" : ""}.`} change="credentials" />
        <Row name="Agent sessions that pass work along" value={owner.config.coordination.enabled ? `on, ${principals.length}` : "off"}
          what="Coding sessions that can hand tasks to each other through Vapula." change="credentials" />
      </Group>
      <Group title="Agents">
        {agents.length ? agents.map((a) => <li key={a.id} className="py-1.5 text-xs text-slate-300">
          <span className="font-medium text-slate-100">{nameOf(a.id)}</span>{" "}
          runs {RUNTIME[a.runtime] ?? a.runtime} on {PROVIDER[a.provider] ?? a.provider}{a.model ? ` (${a.model})` : ""}{a.most ? `, up to ${a.most} ${a.most === "1" ? "job" : "jobs"} at once` : ""}.
        </li>) : <li className="py-1.5 text-xs text-slate-400">No agents yet.</li>}
        <li className="pt-2"><button type="button" onClick={() => onOpenTab("agents")}
          className="rounded-lg border border-white/15 px-2.5 py-1 text-xs font-medium text-slate-200 hover:bg-white/5">Change agents</button></li>
      </Group>
      <Group title="This service">
        {service("require_auth")}{service("drill_frontier_out")}
        <Row name="Job limits" value={changedLimits ? `${changedLimits} changed from the defaults` : "the defaults"}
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
        {" "}<code>VAPULA_OWNER_FORGE_TOKEN_FILE</code>. The full list is in <code>controller/README.md</code>.</p>
      <div><h3 className="mb-1 text-xs font-medium text-white">Service</h3><Table label="Service values" values={host.service} /></div>
      <div><h3 className="mb-1 text-xs font-medium text-white">Job limits</h3><Table label="Job limit values" values={host.limits} /></div>
      <div><h3 className="mb-1 text-xs font-medium text-white">Agents</h3><Table label="Agent values" values={host.agents} /></div>
      <div><h3 className="mb-1 text-xs font-medium text-white">Programs that use Vapula</h3>
        <ul aria-label="API clients" className="space-y-1 text-xs">{owner.config.api_clients.map((c) => <li key={c.name}>
          <span className="font-medium text-slate-100">{c.name}</span>{" "}
          <span className="text-slate-400">{c.owner ? "acts as the owner" : `agents ${list(c.contacts, "any")} · repositories ${list(c.repos, "none")} · may ${list(MAY.filter(([k]) => c[k]).map(([, t]) => t), "nothing")}${c.max_open_jobs ? ` · up to ${c.max_open_jobs} open jobs` : ""}`}</span>
        </li>)}</ul></div>
      <div><h3 className="mb-1 text-xs font-medium text-white">Agent sessions that pass work along</h3>
        <ul aria-label="Coordination principals" className="space-y-1 text-xs">{owner.config.coordination.principals.map((p) => <li key={p.id}>
          <span className="font-medium text-slate-100">{p.id}</span>{" "}
          <span className="text-slate-400">scopes {list(p.scopes, "none")} · repositories {list(p.repos, "any")}{p.beads_actor ? ` · beads as ${p.beads_actor}` : ""}</span>
        </li>)}</ul></div>
    </div>
  </details>;
}
