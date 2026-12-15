export const IPC_PROTOCOL_VERSION = 1 as const;

export type IpcMethod =
  | "snapshot"
  | "staged"
  | "disk_state"
  | "logs"
  | "editor"
  | "files"
  | "dispatch"
  | "subscribe"
  | "validate"
  | "apply"
  | "reload"
  | "probe"
  | "export"
  | "import_preview"
  | "import"
  | "web_launch_url";

export type AppRoute =
  | "home"
  | "file-editor"
  | "general-settings"
  | "providers-models"
  | "codex-settings"
  | "claude-settings"
  | "runtime-settings"
  | "data-management"
  | "webdav-settings"
  | "codex-api-settings"
  | "claude-api-settings"
  | "relay-accounts"
  | "relay-add"
  | "provider-wizard"
  | "route-note"
  | "logs";

export type LogTab =
  | "requests"
  | "service"
  | "actions"
  | "route-trace"
  | "recovery"
  | "online-usage"
  | "scheduled-tasks";

export type ConfigDomain =
  | "providers_models"
  | "codex"
  | "claude"
  | "antigravity"
  | "clients"
  | "runtime"
  | "webdav"
  | "logs"
  | "language"
  | "relay_accounts";

export type LanguagePreference = "system" | "en" | "zh-Hans";

/**
 * Domains that own a versioned raw editor document. Codex and Claude keep
 * their own structured settings; ``clients`` owns the remaining external
 * desktop client configuration files.
 */
export type EditorDomain = "codex" | "claude" | "antigravity" | "clients" | "webdav";

/** Documents the authenticated raw editor can open, per owning domain. */
export type EditorDocument =
  | "config"
  | "auth"
  | "settings"
  | "desktop"
  | "developer"
  | "custom_models"
  | "pi_settings"
  | "pi_models"
  | "pi_auth"
  | "dsh_settings"
  | "dsh_desktop_settings"
  | "opencode_config"
  | "opencode_auth"
  | "codex_agents"
  | "disabled_models"
  | "relay_accounts";

/**
 * One registered external client configuration file. ``path`` is the only
 * local path Core returns to the UI, and only through the read-only ``files``
 * operation that backs the external-settings listing; ``display_path`` is the
 * same file spelled with the user's home directory as ``~`` for display, while
 * every action addresses ``path`` itself.
 */
export interface ClientFile {
  id: string;
  /**
   * ``claude`` covers both Claude apps: Claude Code and Claude Desktop keep
   * their own documents but share the pane's one Claude entry, so ``app`` is
   * what tells the two file groups apart.
   */
  client: "codex" | "claude" | "antigravity" | "pi" | "dsh" | "opencode";
  app?: "claudeCode" | "claudeDesktop";
  domain: "codex" | "claude" | "antigravity" | "clients";
  document:
    | "config"
    | "auth"
    | "settings"
    | "desktop"
    | "developer"
    | "custom_models"
    | "pi_settings"
    | "pi_models"
    | "pi_auth"
    | "dsh_settings"
    | "dsh_desktop_settings"
    | "opencode_config"
    | "opencode_auth"
    | "codex_agents";
  name: string;
  path: string;
  display_path: string;
  language: "json" | "jsonc" | "toml" | "yaml" | "text";
  exists: boolean;
  /**
   * View state of the editor sheet that owns this file: true while the sheet
   * is on screen. Core never sends it; the host's editor target does.
   */
  present?: boolean;
}

export interface SecretState {
  present: boolean;
}

export interface IpcEndpoint {
  kind: "unix_socket" | "named_pipe" | "loopback";
  address: string;
  port?: number;
  one_time_auth: true;
}

export interface ServiceStatus {
  state: "starting" | "running" | "unhealthy" | "stopped" | "unknown";
  detail?: string;
  pid?: number;
  port?: number;
  auto_start_state?: "enabled" | "disabled";
  /**
   * Whether every launch stays in the background (menu bar and proxy only).
   * Unset means the default: a launch presents the providers-and-models
   * window, and the General pane's 启动后在后台运行 switch is off.
   */
  launch_background_state?: "enabled" | "disabled";
  auto_update_enabled?: boolean;
  /**
   * The local port a start would serve on, when something else already holds
   * it.  A start refuses to run rather than moving to another port every
   * client would miss, so this is the pane's cue to offer the one remedy: end
   * the process listening there and start the proxy on that same number.
   */
  port_conflict?: {
    port: number;
  };
  route_recovery?: {
    recovering?: number;
    cooldown?: number;
  };
  webdav?: {
    enabled?: boolean;
    ok?: boolean | null;
    checked_at?: string | null;
    action?: string | null;
  };
}

export interface DraftState {
  dirty: boolean;
  /**
   * Whether a person staged this draft in the editor, as opposed to a draft
   * that is staged only because its journal still holds remote work (a relay
   * account backlog).  A background Apply retries an edit, never a backlog.
   */
  edited: boolean;
  base_revision: number;
  validation: ValidationSummary;
}

export interface DiskState {
  changed: boolean;
  generation: number;
  keep_draft?: boolean;
}

/**
 * The screen one Apply reads instead of the whole snapshot.
 *
 * An Apply needs three facts: the head revision to write on, which domains
 * carry a staged draft, and whether an external edit stands in front of one of
 * them.  Those are a few hundred bytes, while the projection that answers them
 * beside the settings documents is hundreds of kilobytes on a real
 * installation -- a browser host pays for that on every edit.  `risks` carries
 * the confirmation codes a domain requires before its own commit.
 */
export interface StagedPlan {
  revision: number;
  projected_revision: number;
  service: ServiceStatus;
  drafts: Partial<Record<ConfigDomain, DraftState>>;
  disk: Partial<Record<ConfigDomain, DiskState>>;
  risks: Partial<Record<ConfigDomain, string[]>>;
}

export interface ValidationSummary {
  valid: boolean;
  issues: ValidationIssue[];
}

export interface ValidationIssue {
  path: string;
  code: string;
  message: string;
  severity: "error" | "warning";
}

export type RelayBindingStatus =
  | "independent"
  | "linked"
  | "missing_key"
  | "invalid_source"
  | "disabled"
  | "missing_multiplier"
  | "catalog_missing"
  | "login_expired"
  | "unavailable";

export interface RelayKeySource {
  kind: "independent" | "relay";
  station_id?: string;
  account_id?: string;
  resource_id?: string;
}

export interface ProviderKeySummary {
  id: string;
  name: string;
  configured: boolean;
  model_count: number;
  source: RelayKeySource;
  /** Core's own slot: its value is a reference Core holds, never the user's. */
  managed?: boolean;
  binding_status?: RelayBindingStatus;
}

export interface ModelBindingHealth {
  status: RelayBindingStatus;
  detail?: string;
}

export interface ApplyIssue {
  code?: string;
  message?: string;
  operation_id?: string;
  domain?: ConfigDomain;
  station_id?: string;
  account_id?: string;
  resource_id?: string;
  provider_id?: string;
  model_id?: string;
  retryable?: boolean;
}

export type ProviderAuthKind =
  | "api_key"
  | "openai_login"
  | "workbuddy_login"
  | "workbuddy_global_login"
  | "our_free_model_login";

export type ProviderAuthStatus = "signed_out" | "authorizing" | "signed_in" | "expired" | "error" | "unsupported";

export interface ProviderSummary {
  id: string;
  display_name: string;
  enabled: boolean;
  model_count: number;
  api_key: SecretState;
  endpoint: string;
  provider_type?: "custom" | "relay";
  relay_station_id?: string;
  auth_kind?: ProviderAuthKind;
  auth_status?: ProviderAuthStatus;
  /** The secret-free account facts Core last observed in a live read. */
  auth_observed?: Record<string, unknown>;
  /** How long ago that observation was made, in seconds. */
  auth_observed_seconds_ago?: number;
  auth_active?: boolean;
  key_states?: ProviderKeySummary[];
  models?: ProviderModelSummary[];
}

export type ProbeSurfaceName = "openai/responses" | "openai/chat" | "anthropic";

export interface ProbeOriginalRequest {
  method: string;
  url: string;
  headers: Record<string, string>;
  body: Record<string, unknown>;
}

export interface ProbeSurfaceResult {
  surface: ProbeSurfaceName;
  available: boolean;
  status?: string;
  original_request?: ProbeOriginalRequest;
}

export interface ProbeSummary {
  available_surfaces: string[];
  unavailable_surfaces: string[];
  /** Surfaces whose request never completed (rejected or timed out). */
  unreachable_surfaces?: string[];
  /** Aggregate reason: refused, timeout, mixed, or empty when every surface answered. */
  transport?: string;
  statuses: Record<string, string>;
}

export type ProbeDegradationStatus =
  | "matched"
  | "mismatch"
  /**
   * The answers are weaker than the model's: the behavioural battery graded
   * them below the band a full route scores.  Distinct from `mismatch`, which
   * names a different model from a fingerprint.
   */
  | "degraded"
  | "unknown"
  | "unavailable"
  | "unreachable"
  | "skipped"
  | "error";

export interface ProbeDegradationEngine {
  name: string;
  source?: string;
  license?: string;
  revision?: string;
  staged_at?: string;
  mode?: string;
  targets?: string[];
  available?: boolean;
}

/** The fingerprint result for the route behind one requested model name. */
export interface ProbeDegradationResult {
  status: ProbeDegradationStatus;
  target?: string | null;
  protocol?: string;
  /** Brands or self-reported identity the upstream answer carried. */
  label?: string | null;
  /** The upstream verdict: passed, marginal, or failed. */
  verdict?: string;
  score?: number | null;
  /** Non-Anthropic brands the identity probe found in the answer. */
  brands?: string[];
  detectors?: Array<{ name: string; status: string; score?: number | null }>;
  /** Raw request status behind an unreachable or failed deep test. */
  cause?: string;
  detail?: string;
  checked_at?: string;
  /** What a behavioural battery counted: questions, recalls, injected tokens. */
  measurements?: Record<string, unknown>;
  engine?: ProbeDegradationEngine;
}

/** What the model detail pane's deep test will run for this route. */
export interface ModelDeepProbePlan {
  includes_degradation: boolean;
  target?: string | null;
  protocol?: string;
  surface?: string;
  /** The engine this route's deep test will run, so the pane can name it. */
  engine?: ProbeDegradationEngine;
}

export interface ProviderModelSummary {
  id: string;
  display_name: string;
  model_name?: string;
  public_model?: string;
  upstream_model: string;
  enabled: boolean;
  order: number | string;
  api_key_name?: string;
  provider_key_id?: string;
  catalog_mode?: "independent" | "relay_linked";
  source_model_id?: string;
  order_mode?: "manual" | "relay_multiplier";
  manual_order?: number;
  effective_order?: number;
  /** The Codex context window the *public model* declares, written to every route of the group. Read-only here: `public.model_patch` owns the write. */
  max_input_tokens?: number | null;
  /** The window this route's own upstream publishes for it, when its catalog states one. Read-only: the number is the upstream's, not this app's. */
  upstream_context_window?: number | null;
  /**
   * How many requests this route may serve at once, when it states a cap of
   * its own.  `null`/absent is not a missing value: it is this route following
   * the runtime's global limit (`model_concurrency_default` below), while `0`
   * states that the route is deliberately uncapped.
   */
  max_concurrency?: number | null;
  /**
   * The user's own note about this route, in their own words.  Core stores it
   * and hands it back unchanged; it is never sent upstream, never rendered into
   * a model catalog, and never read by routing.
   */
  note?: string;
  binding_health?: ModelBindingHealth;
  upstream_protocol_mode?: "fallback" | "fixed";
  upstream_url_surface?: ProbeSurfaceName;
  /**
   * Whether this route only generates images.  A generator holds no
   * conversation, so the pane draws no 公开上下文 row for one: there is no
   * window to state.
   */
  serves_images?: boolean;
  /** Whether this route only generates video; its probe asks the Videos wire. */
  serves_video?: boolean;
  /**
   * The surfaces this route can be measured on.  One entry means the route is
   * served by a worker this deployment runs, which mounts a single wire: the
   * pane states that protocol instead of offering a choice the route cannot
   * honour.  Absent on a projection that predates the field.
   */
  probe_surfaces?: string[];
  deep_probe?: ModelDeepProbePlan;
  probe?: {
    available: boolean;
    recommended_surface?: ProbeSurfaceName | null;
    summary?: ProbeSummary;
    checked_at?: string;
    degradation?: ProbeDegradationResult;
    /** The last token-rate measurement a speed press produced. */
    speed_test?: ProbeSpeedTest | null;
    /** The largest input rung a 上下文 press accepted. */
    context?: ProbeContextResult | null;
    surfaces?: Record<string, Omit<ProbeSurfaceResult, "surface">>;
  };
}

export interface PublicModelContext {
  /** The window this app hands a client: the group's declaration, else the app's fallback (which keeps its GPT policy for a relay route). */
  context_window: number;
  max_context_window: number;
  /** The value pi.dev recommends for the name, which the pane states beside the field. */
  recommended_context_window: number;
}

export interface ProvidersModelsSummary {
  providers: ProviderSummary[];
  /** Registry defaults per public model, shown when the user sets no limit. */
  model_contexts?: Record<string, PublicModelContext>;
  /** The concurrency cap a route that states none of its own follows. */
  model_concurrency_default?: number;
  revision: number;
}

export interface WebDavStatus {
  enabled: boolean;
  configured: boolean;
  last_probe: "unknown" | "ok" | "failed";
  password: SecretState;
}

export interface LogSummary {
  tab: LogTab;
  available: boolean;
  paused: boolean;
  line_count: number;
  filter: string;
  limit: number;
}

/** One selectable online-usage relay, as the log view's dropdown names it. */
export interface LogSource {
  id: string;
  label: string;
  /**
   * Whether the login behind this relay can be read.  False for an account
   * whose session has lapsed: the entry stays in the list (the user knows this
   * relay) but the dropdown greys it, because a read would answer "no
   * credential".
   */
  available?: boolean;
}

export interface LogView extends LogSummary {
  records: Array<Record<string, unknown> | string>;
  /** The online-usage tab's selectable relays. Present only on that tab. */
  sources?: LogSource[];
  /** The relay whose rows this view carries; "" means none has been chosen. */
  source_id?: string;
  /** Why the chosen relay answered no rows, when it answered none. */
  reason?: string;
  /** Rows the relay reported beyond the page this view carries. */
  remaining?: number;
  /** Matching rows the relay reported across every page. */
  total?: number;
  /** The page Core currently exposes, starting at 1. */
  page?: number;
  /** The number of pages available from rows already fetched. */
  page_count?: number;
  /**
   * How many rows one page holds: how many the online-usage view shows per
   * station page, and how many the 请求 view holds until "load older" is used.
   */
  page_rows?: number;
  /** Whether this answer carried every row the current page requested. */
  complete?: boolean;
  /** Whether the store holds a 请求 row older than the window this view holds. */
  has_older?: boolean;
}

/** One task type and its most recent runs from the scheduled-tasks log view. */
export type ScheduledTaskRecord = {
  id: string;
  state: "waiting" | "running" | "idle" | "blocked";
  interval_seconds: number | null;
  next_run_at: string | null;
  running_since: string | null;
  history: {
    started_at: string;
    finished_at: string;
    duration_ms: number;
    outcome: "succeeded" | "partial" | "failed" | "skipped";
    succeeded?: number;
    failed?: number;
    skipped?: number;
    detail?: Record<string, string | number | boolean>;
    issues?: Record<string, string | number | boolean>[];
  }[];
};

export interface CoreSnapshot {
  protocol_version: typeof IPC_PROTOCOL_VERSION;
  /** Where Core's write head is: the revision an edit is made on. */
  revision: number;
  /**
   * The revision `domains` describes.  It trails `revision` only while Core
   * answers the last committed projection during another thread's write;
   * patches chain on this number, never on the head.  Absent from a Core that
   * predates the field, where the two are always the same.
   */
  projected_revision?: number;
  /**
   * Which Core process answered.  A revision orders writes inside one process
   * only: a replacement Core starts again at zero, and a window that kept the
   * old number would have every write refused as a conflict.  The shared
   * client adopts the new head when this changes.  Absent from an older Core.
   */
  core_instance_id?: string;
  service: ServiceStatus;
  providers_models: ProvidersModelsSummary;
  drafts: Partial<Record<ConfigDomain, DraftState>>;
  disk: Partial<Record<ConfigDomain, DiskState>>;
  webdav: WebDavStatus;
  logs: Record<LogTab, LogSummary>;
  language: LanguagePreference;
  action_summaries?: Partial<Record<ConfigDomain, Record<string, unknown>>>;
  domains: Record<string, unknown>;
}

export interface DispatchAction {
  type: string;
  domain?: ConfigDomain;
  payload?: Record<string, unknown>;
}

export interface IpcParams {
  snapshot: Record<string, never>;
  staged: { domains: ConfigDomain[] };
  disk_state: { domains: ConfigDomain[] };
  logs: { tab: LogTab; revision?: number };
  editor:
    | {
      domain: "codex" | "claude" | "antigravity" | "clients" | "webdav";
      document:
        | "config"
        | "auth"
        | "settings"
        | "desktop"
        | "developer"
        | "custom_models"
        | "pi_settings"
        | "pi_models"
        | "pi_auth"
        | "dsh_settings"
        | "dsh_desktop_settings"
        | "opencode_config"
        | "opencode_auth"
        | "codex_agents"
        | "disabled_models"
        | "relay_accounts";
    }
    | { editor_token: string; text: string };
  files: Record<string, never>;
  dispatch: { action: DispatchAction; revision?: number };
  subscribe: { topics?: ("snapshot" | "patch" | "resync" | "job")[] };
  validate: { domain: ConfigDomain; revision?: number };
  apply: ({ domain: ConfigDomain; domains?: never } | { domains: ConfigDomain[]; domain?: never }) & { revision: number; confirmation?: string | string[] };
  reload: { domain?: ConfigDomain; revision?: number };
  probe: { domain?: "providers_models" | "webdav"; provider_id?: string; model_id?: string; values?: Record<string, unknown>; kind?: "reachability" | "identity" | "precision" | "speed" | "context" | "full" };
  export: { sections: ConfigDomain[]; destination_token: string };
  import_preview: { source_token: string; revision: number };
  import: { import_plan_token: string; sections: ConfigDomain[]; revision: number };
  web_launch_url: Record<string, never>;
}

export interface IpcResults {
  snapshot: { snapshot: CoreSnapshot };
  staged: StagedPlan;
  disk_state: { revision: number; disk: Partial<Record<ConfigDomain, DiskState>> };
  logs: { changed: boolean; revision: number; log: LogView | null };
  editor: {
    domain: "codex" | "claude" | "antigravity" | "clients" | "webdav";
    document:
      | "config"
      | "auth"
      | "settings"
      | "desktop"
      | "developer"
      | "custom_models"
      | "pi_settings"
      | "pi_models"
      | "pi_auth"
      | "dsh_settings"
      | "dsh_desktop_settings"
      | "opencode_config"
      | "opencode_auth"
      | "codex_agents"
      | "disabled_models"
      | "relay_accounts";
    editor_token: string;
    revision: number;
    text: string;
    baseline: string;
  };
  files: { revision: number; files: ClientFile[] };
  dispatch: { revision: number; action_summary?: Record<string, unknown>; changed?: string[]; job_id?: string };
  subscribe: { subscription_id: string };
  validate: { validate: ValidationSummary };
  apply: {
    revision: number;
    applied: boolean;
    domains?: ConfigDomain[];
    status: "applied" | "partial" | "failed";
    completed_operations: number;
    pending_operations: number;
    issues: ApplyIssue[];
  };
  reload: { revision: number };
  probe: {
    ok: boolean;
    protocols: string[];
    detail?: string;
    available?: boolean;
    provider_id?: string;
    model_id?: string;
    unreachable?: boolean;
    recommended_surface?: "openai/responses" | "openai/chat" | "anthropic" | null;
    providers?: { id: string; available: boolean; model_count: number }[];
    models?: string[];
    model_count?: number;
    summary?: { available_surfaces: string[]; unavailable_surfaces: string[]; unreachable_surfaces?: string[]; transport?: string; statuses: Record<string, string> };
    degradation?: ProbeDegradationResult;
    /** Which question this press asked; absent from older Core replies. */
    kind?: "reachability" | "identity" | "precision" | "speed" | "context" | "full";
    /** The speed measurement, present only when that layer ran. */
    speed?: ProbeSpeedResult;
    /** The precision (quantization) check, present only when that layer ran. */
    precise?: ProbePreciseResult;
    /** The speed reading this press produced, present only when it ran. */
    speed_test?: ProbeSpeedTest;
    /** The context ceiling this press measured, present only when that layer ran. */
    context?: ProbeContextResult;
    surfaces?: { surface: string; available: boolean; status?: string; original_request?: { method: string; url: string; headers: Record<string, string>; body: Record<string, unknown> } }[];
  };
  export: { revision: number; section_count: number; sections?: ConfigDomain[] };
  import_preview: { revision: number; import_plan_token: string; detected_sections: ConfigDomain[]; preview: Partial<Record<ConfigDomain, { available: boolean; will_replace_draft: boolean }>> };
  /** The page's own address with this host's launch credential in the fragment. */
  web_launch_url: { url: string };
  import: {
    revision: number;
    draft_domains: ConfigDomain[];
    preview: Partial<Record<ConfigDomain, { available: boolean; will_replace_draft: boolean }>>;
  };
}

export interface IpcRequest<M extends IpcMethod = IpcMethod> {
  protocol_version: typeof IPC_PROTOCOL_VERSION;
  request_id: string;
  method: M;
  params: IpcParams[M];
}

export interface IpcError {
  code: string;
  message: string;
  retryable: boolean;
}

export interface IpcResponse<M extends IpcMethod = IpcMethod> {
  protocol_version: typeof IPC_PROTOCOL_VERSION;
  request_id: string;
  ok: boolean;
  result?: IpcResults[M];
  error?: IpcError;
}

/**
 * The event a subscription can ask for.  A subscriber that names a topic is
 * sent those events, a subscriber that names none is sent every event, and a
 * subscriber that names an empty list is sent nothing.
 */
export type IpcEventTopic = IpcEvent["event"];

/** One entity-level change inside a patch event. */
export interface IpcEventOp {
  domain: ConfigDomain;
  kind: "upsert" | "remove" | "replace";
  id?: string;
  value?: unknown;
}

/** The full projection, sent on first subscription and after a gap. */
export interface SnapshotEvent {
  protocol_version: typeof IPC_PROTOCOL_VERSION;
  event: "snapshot";
  revision: number;
  snapshot: CoreSnapshot;
}

/**
 * Incremental changes against ``base_revision``.
 *
 * ``ops`` moves the named domains; the top-level fields beside them carry the
 * parts of a snapshot no op can describe (a staged draft's dirty flag, the disk
 * markers, the service row, an action summary).  Each is present only when it
 * changed, so a patch is the size of the edit and not a snapshot with ops.
 *
 * ``domain_fields`` carries a domain's fields that no entity op names, keyed by
 * domain: the registry's context table is keyed by public name, not by a row,
 * and a run that adds or renames a model changes one entry of it.  A field
 * whose value is an object on both sides is merged one level (the entries the
 * patch states), so the table costs the entry it moved rather than itself.
 */
export interface PatchEvent {
  protocol_version: typeof IPC_PROTOCOL_VERSION;
  event: "patch";
  base_revision: number;
  revision: number;
  domains: ConfigDomain[];
  service?: CoreSnapshot["service"];
  drafts?: CoreSnapshot["drafts"];
  disk?: CoreSnapshot["disk"];
  action_summaries?: CoreSnapshot["action_summaries"];
  domain_fields?: Partial<Record<ConfigDomain, Record<string, unknown>>>;
  ops: IpcEventOp[];
}

/** The revision moved in a way no patch could describe: read the full state. */
export interface ResyncEvent {
  protocol_version: typeof IPC_PROTOCOL_VERSION;
  event: "resync";
  revision: number;
}

/** Progress and result of a long-running Core operation. */
export interface JobEvent {
  protocol_version: typeof IPC_PROTOCOL_VERSION;
  event: "job";
  job_id: string;
  state: "running" | "done" | "failed";
  revision: number;
  result?: Record<string, unknown>;
}

export type IpcEvent = SnapshotEvent | PatchEvent | ResyncEvent | JobEvent;

export interface IpcTransport {
  send<M extends IpcMethod>(request: IpcRequest<M>): Promise<IpcResponse<M>>;
  subscribe(listener: (event: IpcEvent) => void): () => void;
  /** A host-only route, when this transport offers one beside the protocol. */
  hostRoute?(path: string, body: Record<string, unknown>): Promise<Record<string, unknown>>;
  close?(): void;
}

export interface IpcClient {
  readonly endpoint?: IpcEndpoint;
  /** The newest snapshot already received by this shared desktop runtime. */
  latestSnapshot(): CoreSnapshot | undefined;
  snapshot(): Promise<CoreSnapshot>;
  /**
   * What one Apply would write, in the size of the question.
   *
   * The Apply path asks this instead of reading the projection: it is the head
   * revision, the staged drafts, the disk markers and a domain's confirmation
   * codes, and nothing else.  Reading `snapshot()` for it meant a browser host
   * downloaded every settings document before every edit.
   */
  staged(domains: ConfigDomain[]): Promise<StagedPlan>;
  diskState(domains: ConfigDomain[]): Promise<IpcResults["disk_state"]>;
  logs(tab: LogTab, revision?: number): Promise<IpcResults["logs"]>;
  editor(domain: EditorDomain, document: EditorDocument): Promise<IpcResults["editor"]>;
  files(): Promise<IpcResults["files"]>;
  stageEditor(editorToken: string, text: string): Promise<IpcResults["editor"]>;
  dispatch(action: DispatchAction, revision?: number): Promise<IpcResults["dispatch"]>;
  subscribe(listener: (event: IpcEvent) => void, topics?: IpcEventTopic[]): () => void;
  validate(domain: ConfigDomain, revision?: number): Promise<ValidationSummary>;
  apply(domain: ConfigDomain, revision: number, confirmation?: string | string[]): Promise<IpcResults["apply"]>;
  applyDomains(domains: ConfigDomain[], revision: number, confirmation?: string | string[]): Promise<IpcResults["apply"]>;
  reload(domain?: ConfigDomain, revision?: number): Promise<{ revision: number }>;
  /**
   * Start a probe and wait for the job that answers it.
   *
   * A probe reads the upstream and can take minutes, so Core answers the
   * request with a job id at once and publishes the result as a `job` event.
   * This method is the one place that pair is joined back into the probe
   * result every caller here already draws.
   */
  probe(providerId?: string, modelId?: string, domain?: "providers_models" | "webdav", values?: Record<string, unknown>): Promise<IpcResults["probe"]>;
  export(sections: ConfigDomain[], destinationToken: string): Promise<IpcResults["export"]>;
  previewImport(sourceToken: string, revision: number): Promise<IpcResults["import_preview"]>;
  /**
   * The address this host opens to land already signed in.
   *
   * A native window has proved itself to Core already, so asking for this is
   * that proof spent: the answer carries a credential only this process minted,
   * in a fragment no request path or log sees.
   */
  webLaunchUrl(): Promise<string>;
  importPlan(importPlanToken: string, revision: number, sections: ConfigDomain[]): Promise<IpcResults["import"]>;
  /**
   * A host-only route, when this host has one.
   *
   * The browser host owns two values that belong to no configuration domain —
   * the port it listens on and the password that opens it — so they travel on
   * their own route instead of being forced into the snapshot's shape.  The
   * native hosts have no such route, which is why this is optional: the pane
   * that draws those fields asks whether the host offers it.
   */
  hostRoute?(path: string, body: Record<string, unknown>): Promise<Record<string, unknown>>;
}

export interface NativeWindow {
  open(route: AppRoute): void;
  close(route?: AppRoute): void;
  focus(route: AppRoute): void;
  setContentSize?(route: AppRoute, width: number, height: number): Promise<boolean>;
}

export interface NativeMenuBar {
  setStatus(state: ServiceStatus): void;
  setActions(actions: NativeMenuAction[]): void;
}

export interface NativeTray {
  setStatus(state: ServiceStatus): void;
  setActions(actions: NativeMenuAction[]): void;
}

export interface NativeMenuAction {
  id: string;
  title: string;
  enabled: boolean;
  checked?: boolean;
}

export interface NativeLocalization {
  appTitle: string;
  /**
   * The language preference the strings were drawn from.
   *
   * A page states this on its document (`lang`), which is what a screen reader
   * and a browser's own translation prompt read; the native hosts set their
   * window's language from the system instead. It is the *preference*, not a
   * resolved language: only the host knows what `system` means on its machine.
   */
  language?: LanguagePreference;
  /** Title of the host's own startup-failure dialog. */
  startupFailure: string;
  /** Body of that dialog when the failure carried no message. */
  startupUnknownFailure: string;
  /** Application-menu About item. */
  about: string;
  autoStart: string;
  /** The status menu's Codex model-catalog switch. */
  codexModelCatalog: string;
  serviceUnavailable: string;
  serviceStatus: string;
  serviceStarting: string;
  serviceRunning: string;
  serviceRunningOnPort: string;
  serviceUnhealthy: string;
  serviceStopped: string;
  serviceUnknown: string;
  cancel: string;
  set: string;
  clear: string;
  stage: string;
  find: string;
  findNext: string;
  edit: string;
  undo: string;
  redo: string;
  cut: string;
  copy: string;
  paste: string;
  selectAll: string;
  settings: string;
  reload: string;
  closeWindow: string;
  menuQuit: string;
  version: string;
  build: string;
  ok: string;
  invalidText: string;
  routeHome: string;
  routeProvidersModels: string;
  routeCodexSettings: string;
  routeClaudeSettings: string;
  routeGeneralSettings: string;
  routeRuntimeSettings: string;
  routeDataManagement: string;
  routeWebDavSettings: string;
  routeDirectApiSettings: string;
  routeRouteNote: string;
  routeProviderWizard: string;
  routeFileEditor: string;
  routeLogs: string;
  /**
   * The words a child surface states beside its own footer buttons while a save
   * it handed over is in flight.  A child reports its own work there — never in
   * a status bar of its own, and never in the window that opened it.
   */
  childSaving: string;
  providerAuthInstruction?: string;
  providerAuthCode?: string;
  providerAuthCopy?: string;
  providerAuthBlocked?: string;
  /**
   * The page's station sign-in form.  A browser host has no WebKit the station
   * could sign into, so its answer is a form Core posts itself; these are the
   * words around it.  `relaySignInTitle` carries the account's label as
   * `{label}`.
   */
  relaySignInTitle?: string;
  relaySignInHint?: string;
  relaySignInOrigin?: string;
  relaySignInAccount?: string;
  relaySignInPassword?: string;
  relaySignInRemember?: string;
  relaySignInRememberHint?: string;
  relaySignInRejected?: string;
  relaySignInUnreachable?: string;
  relaySignInLimit?: string;
  /** The station signs in by email, and the form was given a bare name. */
  relaySignInEmailRequired?: string;
  /** The account field of a station that signs in by email. */
  relaySignInEmail?: string;
  /** The window case's action that raises a sign-in window again. */
  relayBrowserShow?: string;
  /** What the wait says while Core holds the station's window open. */
  relayBrowserWaiting?: string;
  /** The post-login question: keep the password, or only the login. */
  relayRememberPasswordTitle?: string;
  relayRememberPasswordBody?: string;
  relayRememberPasswordKeep?: string;
  relayRememberSessionOnly?: string;
  /** A sign-in window that could not be opened at all, named as a sentence. */
  relayBrowserUnavailable?: string;
  /** A browser was installed and the window never appeared. */
  relayBrowserLaunchFailed?: string;
  /** The form's own primary button; the panes' word for the same action. */
  relaySignInSubmit?: string;
  /** The read-only code viewer's own record label, read to a screen reader. */
  logOriginal?: string;
  modelChooserTitle: string;
  modelChooserHeading: string;
  modelChooserProvider: string;
  modelChooserKey: string;
  modelChooserSearch: string;
  modelChooserAll: string;
  modelChooserSelectAllVisible: string;
  modelChooserInvert: string;
  modelChooserInvertVisible: string;
  modelChooserAddSelected: string;
  modelChooserCount: string;
  modelChooserCountFiltered: string;
  modelChooserCountSelected: string;
  modelChooserEmpty: string;
  modelChooserNoMatches: string;
  fileFilterJson: string;
  fileFilterAll: string;
}

/**
 * One relay group offered by the station, as the group manager sheet sees it:
 * `label` heads the picker with its rate, `name` fills the list's group column,
 * and `rate` reports the group's 倍率 on its own.
 */
export type RelayGroupManagerGroup = { id: string; label: string; name: string; rate: string };
/**
 * One relay API key with the group it currently belongs to: its rate, whether
 * Core holds a credential for it, and the models the station reports for it.
 * Even a masked prefix/suffix is credential material, so `hint` is only Core's
 * presence sentinel; the sheet reads the real value through Core's native
 * capability and shows it in the key-value row.
 */
export type RelayGroupManagerKey = {
  id: string;
  name: string;
  groupID: string;
  groupLabel: string;
  multiplier: string;
  hint: string;
  /** The station's model list for the key, in its own order (模型列表). */
  models: string[];
  enabled: boolean;
};
/**
 * The group manager sheet's own content: what the sheet opens on, and what a
 * live update replaces it with while the sheet stays open.  `accountLabel` is
 * the caption under the title, `autoGrouping` the switch's state.
 */
export type RelayGroupManagerSnapshot = {
  accountLabel: string;
  groups: RelayGroupManagerGroup[];
  keys: RelayGroupManagerKey[];
  autoGrouping: boolean;
};
/** Localized labels for the native group manager sheet. */
export type RelayGroupManagerLabels = {
  listLabel: string;
  addLabel: string;
  removeLabel: string;
  nameLabel: string;
  groupLabel: string;
  multiplierLabel: string;
  /**
   * The plaintext value row, which the sheet fills through Core's native
   * capability; the value never crosses this boundary.
   */
  valueLabel: string;
  /** The copy icon button's accessibility name, since a glyph button states no hover tip. */
  copyLabel: string;
  failedLabel: string;
  /** The selected key's model list section title (模型列表). */
  modelsLabel: string;
  /** `common.none`: the placeholder for an empty detail value. */
  emptyLabel: string;
  enabledLabel: string;
  newKeyName: string;
  autoGroupingLabel: string;
  /** The 自动分组 help mark's popup: what the switch does to the station's keys. */
  autoGroupingHelp: string;
  /** The label for a key whose group the station no longer offers. */
  ungroupedLabel: string;
  closeLabel: string;
  applyLabel: string;
  /** The Close confirmation shown while the draft would lose edits. */
  discardTitle: string;
  discardBody: string;
  /** The confirmation's own action label, e.g. 放弃更改. */
  discardConfirm: string;
  /** The footer line the sheet shows while its rows are still loading. */
  loadingLabel: string;
};
/**
 * What the sheet returns: the auto-grouping switch plus the key edits the user
 * staged in it. The provider window stages them through the Core actions.
 */
export type RelayGroupManagerResult = {
  autoGrouping: boolean;
  creates: Array<{ name: string; groupID: string }>;
  updates: Array<{ keyID: string; name: string; groupID: string; enabled: boolean }>;
  deletes: string[];
};

export interface NativeLeafAdapter {
  window: NativeWindow;
  menuBar: NativeMenuBar;
  tray: NativeTray;
  openFilePicker(options: { purpose: "import" }): Promise<string | undefined>;
  saveFilePicker(options: { suggestedName: string }): Promise<string | undefined>;
  showActionMenu(options: { title: string; items: string[]; anchor: NativeMenuAnchor }): Promise<number | undefined>;
  /**
   * The same menu with one submenu per group, so a long model list stays
   * navigable under its provider.  Resolves the chosen group/item pair.
   */
  showGroupedActionMenu?(options: { title: string; groups: Array<{ title: string; items: string[] }>; anchor: NativeMenuAnchor }): Promise<{ group: number; item: number } | undefined>;
  /**
   * One question with one primary answer, drawn by the app's own decision
   * surface on both hosts.  `destructive` marks an answer that cannot be
   * undone (删除, 放弃更改), so it draws the way every other destructive answer
   * in the app draws.  `cancelLabel` names the answer that dismisses the
   * question — the host's own 取消 unless the caller's question means more by
   * it (a move that would be cancelled rather than a question that would be
   * left unanswered).
   */
  showConfirmation(options: { title: string; message: string; confirmLabel: string; cancelLabel?: string; destructive?: boolean }): Promise<boolean>;
  textPrompt?(options: { title: string; value: string; confirmLabel: string; cancelLabel?: string }): Promise<string | null>;
  showReadOnlyText(options: { title: string; text: string; closeLabel: string; language: "json" | "toml" | "text"; html: string }): Promise<void>;
  /**
   * Show an official provider login through the platform-owned auth surface.
   * The native host never returns page fields, cookies, tokens, or other
   * credential material to the shared UI.
   */
  showProviderAuth?(options: {
    provider: "openai";
    /** Stable per-account identity used to isolate concurrent native auth windows. */
    fingerprint?: string;
    verificationURL: string;
    userCode?: string;
    title: string;
    closeLabel: string;
    /** The window's own reload action: a page that stalled can be retried. */
    reloadLabel: string;
    /** The same page in the system browser, for a WebKit the site refuses. */
    browserLabel: string;
  }): Promise<void>;
  /**
   * Native subordinate sheet: the station's keys with their groups. Present
   * only on a host that can present it; a browser page leaves it undefined so
   * the pane disables the control instead of offering one that does nothing.
   */
  showGroupManager?(options: {
    title: string;
    /** The account that owns the keys; names the copy action's secret target. */
    accountId: string;
    labels: RelayGroupManagerLabels;
    /**
     * True while the account's aligned layout is still loading: the sheet shows
     * the rows it opened on behind its loading line and keeps them read-only
     * until `updateGroupManager` replaces them.
     */
    loading?: boolean;
  } & RelayGroupManagerSnapshot): Promise<RelayGroupManagerResult | undefined>;
  /**
   * The next 保存并关闭 request from the open 分组管理 sheet, held until the
   * sheet hands its staged edits over.  The sheet stays open (and locked over
   * the window that opened it) while the caller writes and applies them, and
   * states the outcome in its own status strip through
   * `finishGroupManagerApply`.  Resolves undefined when the sheet ends instead
   * of saving — a call with no sheet open answers immediately, so a caller
   * waits for the next request by asking again.
   */
  awaitGroupManagerApply?(): Promise<RelayGroupManagerResult | undefined>;
  /**
   * Answer an apply request: the sheet shows `status` in its own status strip
   * and either closes (the save landed) or keeps its rows — and its 保存并关闭 —
   * for another try.
   */
  finishGroupManagerApply?(options: { status: string; close: boolean }): Promise<void>;
  /**
   * Replace the open sheet's content with a later snapshot of the same account
   * and end its loading state, so the sheet never holds the window closed for a
   * station round trip.  Resolves false when no sheet is open — a load that
   * lands after Close changes nothing.
   */
  updateGroupManager?(options: RelayGroupManagerSnapshot): Promise<boolean>;
  /**
   * Ask which of `models` to add, and answer with the ticks.
   *
   * On a host that also offers `finishModelsToAdd`, the chooser's 添加 is a
   * *hand-over*: the window stays up with its button reporting the write, and
   * the pane's answer is what takes it down.  That is the same two steps 分组管理
   * makes (``awaitGroupManagerApply``/``finishGroupManagerApply``), and for the
   * same reason — the write is the pane's, but the person is still looking at
   * the chooser, so a window that closed on the press left the rows they had
   * just ticked invisible behind it.  A host without `finishModelsToAdd` closes
   * its chooser when it answers, exactly as before.
   */
  chooseModelsToAdd(options: {
    models: string[];
    providerName: string;
    keyName: string;
  }): Promise<string[] | undefined>;
  /**
   * Answer the open chooser's 添加.
   *
   * `status` is stated in the chooser's own strip, like 分组管理's 保存并关闭: a
   * saved import reads 已保存, a refused one names its cause.  `close` is the
   * answer to "did the rows land?" — true ends the window, false keeps it, its
   * ticks and its 添加 button for another try, and resolves with the next 添加
   * the person presses (undefined when they give up and close it).
   */
  finishModelsToAdd?(options: { status: string; close: boolean }): Promise<string[] | undefined>;
  editSecret(options: {
    domain: "providers_models" | "codex" | "claude" | "runtime" | "webdav";
    field: string;
    target?: string;
    title: string;
    allowClear: boolean;
  }): Promise<{ revision: number; present: boolean } | undefined>;
  clearSecret(options: {
    domain: "providers_models" | "codex" | "claude" | "runtime" | "webdav";
    field: string;
    target?: string;
  }): Promise<{ revision: number; present: boolean } | undefined>;
  /** Plaintext read/stage for the one credential the UI draws in the clear. */
  readSecret?(options: {
    domain: "providers_models" | "codex" | "claude" | "runtime" | "webdav";
    field: string;
    target?: string;
  }): Promise<{ present: boolean; value?: string } | undefined>;
  stageSecret?(options: {
    domain: "providers_models" | "codex" | "claude" | "runtime" | "webdav";
    field: string;
    target?: string;
    value: string;
  }): Promise<{ revision: number; present: boolean } | undefined>;
  copySecret(options: {
    // A key the workspace can copy without ever receiving it: the relay
    // station's key and the provider's own stored key, both read through
    // Core's one-shot plaintext capability.
    domain: "providers_models" | "relay_accounts";
    field: "api_key";
    target: string;
  }): Promise<boolean>;
  relayLogin(options: {
    accountId: string;
    /** "" (or "auto") settles the station family from the page's own answer, so
     * the sign-in window opens at once instead of waiting on a pair of network
     * probes that ask the same questions before it can appear. */
    type: "newapi" | "sub2api" | "";
    label: string;
    origin: string;
    language: LanguagePreference;
    username?: string;
    /** The account's own remember-password preference, so a re-sign-in does not silently clear it. */
    rememberPassword?: boolean;
    /** The account's own 自动分组 switch, so a re-sign-in need not ask again. */
    autoGrouping?: boolean;
    embedded?: boolean;
    /** Pending login: Core creates the account shell only after sign-in succeeds. */
    pendingAccount?: boolean;
    stationId?: string;
    stationName?: string;
    stationType?: "newapi" | "sub2api";
    stationOrigin?: string;
    /** The station's sign-in form, from Core's own table: the origin is the
     * station's front door, which a sub2api station answers with a marketing
     * home.  Absent leaves the window on the origin rather than a guess. */
    signInPath?: string;
  }): Promise<{ revision: number; loginStatus: "signed_in"; username: string } | undefined>;
  cancelRelayLogin(): void;
  restoreRelaySession(options: {
    accountId: string;
    type: "newapi" | "sub2api";
    label: string;
    origin: string;
    username?: string;
  }): Promise<{ revision: number; loginStatus: "signed_in" | "signed_out" | "expired"; username: string } | undefined>;
  openRelayLogs(options: {
    accountId: string;
    type: "newapi" | "sub2api";
    label: string;
    origin: string;
    language: LanguagePreference;
    /** The usage log's page, from Core's table. */
    usageLogsPath?: string;
  }): Promise<void>;
  /**
   * Show a signed-in station's dashboard in the app's own authenticated
   * browser.  The dashboard session is a cookie in this app's browser data
   * store and cannot be handed to another browser, so the default browser is
   * not a substitute: this surface is the one place the session already is.
   * Optional because a host may have no such browser; a caller then falls back
   * to opening the station's origin.
   */
  openRelayDashboard?(options: {
    accountId: string;
    type: "newapi" | "sub2api";
    label: string;
    origin: string;
    language: LanguagePreference;
    /** The console's page, from Core's table: `/` is a marketing home. */
    dashboardPath?: string;
  }): Promise<void>;
  clearRelayPassword(accountId: string): Promise<void>;
  clearRelayCredentials(accountId: string): Promise<void>;
  /**
   * Present only on a host that can register a login item. A browser page
   * cannot, so its absence is what turns 开机自启动 into a stated limitation
   * instead of a switch that answers `saved` and changes nothing.
   */
  setLaunchAtLogin?(enabled: boolean): Promise<void>;
  /** Synchronize the saved Core preference with the desktop updater. */
  setAutoUpdateEnabled?(enabled: boolean): void;
  /** Native About/version panel (app version and build). */
  showVersion?(): void;
  /** App and bundled LiteLLM versions for the shared About pane. */
  versionInfo?(): Promise<{ app: string; litellm: string; icon?: string }>;
  /** Open an http(s) URL in the user's browser. */
  openExternalURL?(url: string): void;
  /**
   * Reveal one registered configuration file in Finder or Explorer. A file
   * that does not exist yet opens its nearest existing parent directory. The
   * native host validates the path; this never grants filesystem access.
   */
  revealFile?(path: string): void;
  /**
   * Present the raw file editor as this platform's own sub-sheet for one
   * registered client document. macOS attaches it to the settings window,
   * where it blocks the pane while it is open (mirroring the provider wizard).
   */
  openFileEditor?(target: string): void;
  /** Create the editor sheet's window (and boot its editor) ahead of time. */
  prepareFileEditor?(): void;
  /**
   * Present one route's note as this platform's own child window.
   *
   * The payload is the shared UI's JSON description of the route whose note is
   * being edited (provider id, model id, and the note it opened on); the host
   * passes it through untouched, exactly as ``openFileEditor`` does for the raw
   * editor.  A note is a form with a text area, so it is a child window and
   * never a card drawn over the inspector.
   */
  openRouteNote?(target: string): void;
  /** The note target the host currently asks its child window to show, as JSON. */
  pendingRouteNoteTarget?(): string;
  /** Create both API edit windows and boot their roots ahead of time. */
  prepareDirectApiWindows?(): void;
  /** The document the host currently asks the editor sheet to show, as JSON. */
  pendingFileEditorTarget?(): string;
  setLocalization(strings: NativeLocalization): void;
  setShortcuts(shortcuts: Record<string, string>): void;
  /**
   * End this page's own session.
   *
   * Only the browser host has one to end: the desktop hosts hold their lease
   * in memory, inside a process a person quits rather than signs out of, so
   * they leave this undefined and the settings shell draws no 退出登录 for them.
   */
  signOutWebSession?(): Promise<void>;
}

/** The triggering control's window-local rectangle, in React Native DIPs. */
/**
 * One speed measurement.
 *
 * `basis` is part of the finding, not a detail: a rate divided out of the
 * endpoint's own usage block and a rate counted from the words it wrote are
 * different claims, and a reader has to be able to tell which one they have.
 * An absent rate means the stream arrived in one burst, where no generation
 * window exists to divide by.
 */
/**
 * One token-rate measurement, as the speed check reports it.
 *
 * `first_token_seconds` is the wait before the route said anything at all.
 * `output_token_count_per_second` is measured over the time the rounds spent
 * emitting, not the wall clock, so the prefill between rounds does not enter
 * the denominator.  `counted_by` says whether the count is the upstream's own
 * statement or this side's tally, because those are different claims.
 */
export interface ProbeSpeedTest {
  status: string;
  target?: string | null;
  protocol?: string;
  surface?: string;
  output_token_count_per_second?: number | null;
  output_token_count?: number;
  first_token_seconds?: number | null;
  counted_by?: "upstream" | "estimate" | "";
  seconds?: number;
  window_seconds?: number;
  rounds?: number;
  sample?: string;
  detail?: string;
  checked_at?: string;
  original_request?: { method: string; url: string; headers: Record<string, string>; body: Record<string, unknown> };
}

/**
 * The 上下文 reading: the largest input rung the route accepted.
 *
 * `accepted` is a bucket the ladder took, never an exact invented number:
 * `floor` is the rung below it, so the ceiling reads "above floor, up to
 * accepted".  `top` says the last rung was accepted, which means the ceiling
 * is at least that large and the ladder could not go higher.
 */
export interface ProbeContextResult {
  status: string;
  target?: string | null;
  protocol?: string;
  surface?: string;
  /** The largest input the route accepted: a proven lower bound. */
  accepted?: number | null;
  /** The first size it refused on size: the bucket's upper bound, absent at the top. */
  rejected?: number | null;
  ladder_top?: number | null;
  top?: boolean;
  value?: string;
  calls?: number;
  cause?: string;
  detail?: string;
  checked_at?: string;
}

export interface ProbeSpeedResult {
  available: boolean;
  status: string;
  surface?: string;
  basis?: "usage" | "text" | "";
  first_token_ms?: number | null;
  tokens_per_second?: number | null;
  total_ms?: number | null;
  output_tokens?: number | null;
  detail?: string;
}

/**
 * The precision check.
 *
 * A dilution test is a comparison, so the two answers below are different
 * things: `verdict` says how this route compares with a baseline it was
 * measured against, while a `captured` status means no baseline existed and one
 * was just recorded.  Reporting the second as "match" would say a route agrees
 * with itself, which is the one answer a dilution check must never give.
 */
export interface ProbePreciseResult {
  status: string;
  verdict?: string;
  mean_jsd?: number | null;
  comparable_cells?: number | null;
  self_consistent?: boolean | null;
  thresholds?: Record<string, unknown>;
  detail?: string;
  captured_at?: string;
}

export interface NativeMenuAnchor {
  x: number;
  y: number;
  width: number;
  height: number;
}
