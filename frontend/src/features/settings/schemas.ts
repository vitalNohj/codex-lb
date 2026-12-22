import { z } from "zod";

import { LocalLoginPolicySchema, StrictLocalLoginPolicySchema } from "@/features/auth/schemas";
import { DEFAULT_DASHBOARD_LAYOUT } from "@/features/dashboard/layout";
import { ExcludedModelsStateSchema } from "@/features/settings/lib/excluded-models-state";

const RoutingStrategySchema = z.enum([
  "usage_weighted",
  "round_robin",
  "capacity_weighted",
  "weekly_first",
  "sequential_drain",
  "reset_drain",
  "single_account",
  "relative_availability",
  "fill_first",
]);
const UpstreamStreamTransportSchema = z.enum([
  "auto",
  "http",
  "websocket",
]);
const HttpDownstreamTransportPolicySchema = z.enum([
  "smart",
  "always_http",
  "always_websocket",
  "pinned",
]);
const LimitWarmupWindowsSchema = z.enum([
  "primary",
  "secondary",
  "both",
]);
const AdditionalQuotaRoutingPolicySchema = z.enum([
  "inherit",
  "normal",
  "burn_first",
  "preserve",
]);
const SettingScalarSchema = z.union([z.number(), z.string(), z.boolean()]);

// Where an inheritable setting's effective value comes from: the dashboard
// column, the environment (column NULL, env differs from the code default) or
// the code default. Keyed by the backend setting name (snake_case).
export const SettingProvenanceSchema = z.object({
  source: z.enum(["dashboard", "env", "default"]),
  envValue: SettingScalarSchema.nullable().optional().default(null),
  default: SettingScalarSchema.nullable().optional().default(null),
});

const AdditionalQuotaPolicySchema = z.object({
  quotaKey: z.string(),
  displayLabel: z.string(),
  routingPolicy: AdditionalQuotaRoutingPolicySchema,
  modelIds: z.array(z.string()).optional().default([]),
});
const CustomAliasCatalogEntrySchema = z.object({
  contextLength: z.number().int().positive().optional(),
});
/**
 * Ordered failover targets for one alias; `targets[0]` is preferred. The
 * server stores every alias in this shape, including one-target aliases.
 */
export const ModelAliasPoolSchema = z.object({
  targets: z.array(z.string()).min(1),
});
export type ModelAliasPool = z.infer<typeof ModelAliasPoolSchema>;

export const AliasPoolTargetHealthSchema = z.object({
  state: z.enum(["healthy", "cooling"]),
  until: z.iso.datetime({ offset: true }).nullable().optional(),
  lastStatus: z.number().int().nullable().optional(),
  lastError: z.string().nullable().optional(),
});
export type AliasPoolTargetHealth = z.infer<typeof AliasPoolTargetHealthSchema>;

export const AliasPoolsHealthResponseSchema = z.object({
  aliases: z.record(z.string(), z.record(z.string(), AliasPoolTargetHealthSchema)),
});
export type AliasPoolsHealthResponse = z.infer<typeof AliasPoolsHealthResponseSchema>;
const LimitWarmupModelSchema = z.string().min(1).max(128);
const LimitWarmupPromptSchema = z.string().min(1).max(512);
const WeeklyPaceWorkingDaysValueSchema = z.string().regex(/^[0-6](,[0-6])*$/);
const WeeklyPaceWorkingDaysSchema = WeeklyPaceWorkingDaysValueSchema.default("0,1,2,3,4,5,6");
const WeeklyPaceSmoothingMinutesSchema = z.union([
  z.literal(15),
  z.literal(30),
  z.literal(60),
  z.literal(120),
  z.literal(240),
]);
const ClaudeSidecarStatusValueSchema = z.enum(["disabled", "missing_api_key", "unreachable", "unauthorized", "healthy", "error"]);
const ThirdPartySidecarStatusValueSchema = z.enum([
  "disabled",
  "missing_api_key",
  "unreachable",
  "unauthorized",
  "healthy",
  "error",
]);
export const SidecarReasoningEffortSchema = z.enum([
  "none",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
]);
const SidecarDefaultReasoningEffortSchema = SidecarReasoningEffortSchema.nullable()
  .optional()
  .default(null);
export const SidecarModelPrefixSchema = z.object({
  prefix: z.string().trim().min(1).max(64).transform((value) => value.toLowerCase()),
  strip: z.boolean().optional().default(false),
});
const SidecarModelPrefixesSchema = z.array(SidecarModelPrefixSchema).max(32);
const RequiredSidecarModelPrefixesSchema = SidecarModelPrefixesSchema.min(1);
const SidecarFullModelsSchema = z.array(z.string().trim().min(1).max(256)).max(256);

const OpenAICompatHttpUrlSchema = z
  .string()
  .trim()
  .min(1)
  .max(2048)
  .refine(
    (value) => {
      try {
        const parsed = new URL(value);
        return parsed.protocol === "http:" || parsed.protocol === "https:";
      } catch {
        return false;
      }
    },
    { message: "Base URL must be an http(s) URL" },
  );

export const OpenAICompatEndpointResponseSchema = z.object({
  id: z.string().uuid(),
  name: z.string().trim().min(1).max(64),
  enabled: z.boolean().optional().default(false),
  baseUrl: OpenAICompatHttpUrlSchema,
  apiKeyConfigured: z.boolean().optional().default(false),
  modelPrefixes: SidecarModelPrefixesSchema.optional().default([]),
  fullModels: SidecarFullModelsSchema.optional().default([]),
  connectTimeoutSeconds: z.number().positive().optional().default(8),
  requestTimeoutSeconds: z.number().positive().optional().default(600),
  modelsCacheTtlSeconds: z.number().nonnegative().optional().default(60),
  defaultReasoningEffort: SidecarDefaultReasoningEffortSchema,
  lastHealthStatus: z.string().nullable().optional().default(null),
  lastHealthMessage: z.string().nullable().optional().default(null),
  lastCheckedAt: z.string().datetime({ offset: true }).nullable().optional().default(null),
  lastModelCount: z.number().int().nonnegative().nullable().optional().default(null),
});

export const OpenAICompatEndpointUpdateSchema = z.object({
  id: z.string().uuid().optional(),
  name: z.string().trim().min(1).max(64),
  enabled: z.boolean().optional().default(false),
  baseUrl: OpenAICompatHttpUrlSchema,
  apiKey: z.string().trim().max(4096).optional(),
  clearApiKey: z.boolean().optional(),
  modelPrefixes: SidecarModelPrefixesSchema.optional().default([]),
  fullModels: SidecarFullModelsSchema.optional().default([]),
  connectTimeoutSeconds: z.number().positive().optional().default(8),
  requestTimeoutSeconds: z.number().positive().optional().default(600),
  modelsCacheTtlSeconds: z.number().nonnegative().optional().default(60),
  defaultReasoningEffort: SidecarReasoningEffortSchema.nullable().optional(),
});

export const ClaudeSidecarPlanTypeSchema = z.enum(["pro", "max5", "max20", "custom"]);
export const ClaudeSidecarAuthPlanSchema = z.object({
  authIndex: z.string().trim().min(1).max(255).nullable().optional(),
  email: z.string().trim().min(1).max(255).nullable().optional(),
  source: z.string().trim().min(1).max(255).nullable().optional(),
  planType: ClaudeSidecarPlanTypeSchema,
  primaryTokenBudget: z.number().int().positive().nullable().optional(),
  secondaryTokenBudget: z.number().int().positive().nullable().optional(),
});

export const DashboardLayoutSchema = z.object({
  requests: z.boolean().optional().default(DEFAULT_DASHBOARD_LAYOUT.requests),
  tokens: z.boolean().optional().default(DEFAULT_DASHBOARD_LAYOUT.tokens),
  estimatedCost: z.boolean().optional().default(DEFAULT_DASHBOARD_LAYOUT.estimatedCost),
  conversations: z.boolean().optional().default(DEFAULT_DASHBOARD_LAYOUT.conversations),
  errorRate: z.boolean().optional().default(DEFAULT_DASHBOARD_LAYOUT.errorRate),
  usage: z.boolean().optional().default(DEFAULT_DASHBOARD_LAYOUT.usage),
  accounts: z.boolean().optional().default(DEFAULT_DASHBOARD_LAYOUT.accounts),
  requestLogs: z.boolean().optional().default(DEFAULT_DASHBOARD_LAYOUT.requestLogs),
});

export const DashboardLayoutUpdateSchema = z.object({
  requests: z.boolean().optional(),
  tokens: z.boolean().optional(),
  estimatedCost: z.boolean().optional(),
  conversations: z.boolean().optional(),
  errorRate: z.boolean().optional(),
  usage: z.boolean().optional(),
  accounts: z.boolean().optional(),
  requestLogs: z.boolean().optional(),
});

export const DashboardSettingsSchema = z
  .object({
    stickyThreadsEnabled: z.boolean(),
    cliproxyCapacityRoutingEnabled: z.boolean().optional().default(true),
    upstreamStreamTransport:
      UpstreamStreamTransportSchema.optional().default("auto"),
    prohibitFastMode: z.boolean().optional().default(false),
    httpDownstreamTransportPolicy:
      HttpDownstreamTransportPolicySchema.optional().default("smart"),
    upstreamProxyRoutingEnabled: z.boolean().optional().default(false),
    upstreamProxyDefaultPoolId: z.string().nullable().optional().default(null),
    preferEarlierResetAccounts: z.boolean(),
    preferEarlierResetWindow: z.enum(["primary", "secondary"]).optional().default("secondary"),
    showResetCreditBadges: z.boolean().optional().default(true),
    autoRedeemResetCreditsBeforeExpiry: z.boolean().optional().default(false),
    showResetCreditExpiryBadge: z.boolean().optional().default(true),
    routingStrategy: RoutingStrategySchema.optional().default("usage_weighted"),
    subagentAccountPreference: z.enum(["off", "parent_bound_only", "always"]).optional().default("off"),
    relativeAvailabilityPower: z.number().positive().optional().default(2),
    relativeAvailabilityTopK: z
      .number()
      .int()
      .min(1)
      .max(20)
      .optional()
      .default(5),
    singleAccountId: z.string().nullable().optional().default(null),
    proxyAccountResponseCreateLimit: z.number().int().min(0).optional().default(4),
    proxyAccountResponseCreateLimitEnvironmentValue: z.number().int().min(0).optional().default(4),
    proxyAccountResponseCreateLimitOverride: z.number().int().min(0).nullable().optional().default(null),
    proxyAccountStreamLimit: z.number().int().min(0).optional().default(8),
    proxyAccountStreamLimitEnvironmentValue: z.number().int().min(0).optional().default(8),
    proxyAccountStreamLimitOverride: z.number().int().min(0).nullable().optional().default(null),
    proxyAccountStreamRecoveryReserve: z.number().int().min(0).optional().default(1),
    proxyAccountStreamRecoveryReserveEnvironmentValue: z.number().int().min(0).optional().default(1),
    proxyAccountStreamRecoveryReserveOverride: z.number().int().min(0).nullable().optional().default(null),
    proxyApiKeyFairShareCongestionThresholdPct: z.number().int().min(0).max(100).optional().default(0),
    proxyApiKeyFairShareCongestionThresholdPctEnvironmentValue: z
      .number()
      .int()
      .min(0)
      .max(100)
      .optional()
      .default(0),
    proxyApiKeyFairShareCongestionThresholdPctOverride: z
      .number()
      .int()
      .min(0)
      .max(100)
      .nullable()
      .optional()
      .default(null),
    // C2-2 routing/overload: effective values; `provenance[<snake_name>]`
    // says whether the dashboard, the environment or the default owns each.
    proxyOverloadIsolationSeconds: z.number().int().min(0).optional().default(1800),
    proxyAccountErrorRateWeightingEnabled: z.boolean().optional().default(true),
    // Response side keeps the environment bound only (an inherited env value
    // above the dashboard write cap of 100 must still parse).
    proxyAccountInflightPenaltyPct: z.number().min(0).optional().default(2.5),
    proxyAccountLeaseTokenWeight: z.number().min(0).optional().default(1),
    proxyAccountLeaseTtlSeconds: z.number().positive().optional().default(900),
    openaiCacheAffinityMaxAgeSeconds: z
      .number()
      .int()
      .positive()
      .optional()
      .default(300),
    dashboardSessionTtlSeconds: z
      .number()
      .int()
      .min(3600)
      .optional()
      .default(31536000),
    stickyReallocationBudgetThresholdPct: z.number().min(0).max(100).optional(),
    stickyReallocationPrimaryBudgetThresholdPct: z.number().min(0).max(100).optional(),
    stickyReallocationSecondaryBudgetThresholdPct: z.number().min(0).max(100).optional(),
    additionalQuotaRoutingPolicies: z
      .record(z.string(), AdditionalQuotaRoutingPolicySchema)
      .optional(),
    modelAliases: z.record(z.string(), ModelAliasPoolSchema).optional(),
    customAliasCatalog: z.record(z.string(), CustomAliasCatalogEntrySchema).optional().default({}),
    additionalQuotaPolicies: z.array(AdditionalQuotaPolicySchema).optional().default([]),
    warmupModel: z.string().trim().min(1).optional().default("gpt-5.4-mini"),
    importWithoutOverwrite: z.boolean(),
    totpRequiredOnLogin: z.boolean(),
    // Defaults cover a mixed-version rollout against an older backend.
    totpRequiredForAdminRole: z.boolean().optional().default(false),
    // Who may still sign in with a local password; database only, never an env var.
    localLoginPolicy: LocalLoginPolicySchema.optional().default("enabled"),
    usersWithoutTotpCount: z.number().int().min(0).optional().default(0),
    adminsWithoutTotpCount: z.number().int().min(0).optional().default(0),
    apiKeyAuthEnabled: z.boolean(),
    hideUpstreamQuotaFromApiKeys: z.boolean().optional().default(false),
    limitWarmupEnabled: z.boolean().optional().default(false),
    limitWarmupWindows: LimitWarmupWindowsSchema.optional().default("both"),
    limitWarmupModel: LimitWarmupModelSchema.optional().default("auto"),
    limitWarmupPrompt: LimitWarmupPromptSchema.optional().default("Say OK."),
    limitWarmupCooldownSeconds: z.number().int().min(60).optional().default(3600),
    limitWarmupExhaustedThresholdPercent: z
      .number()
      .nonnegative()
      .max(100)
      .optional()
      .default(0),
    limitWarmupIdleThresholdPercent: z
      .number()
      .positive()
      .max(100)
      .optional()
      .default(1),
    limitWarmupMinAvailablePercent: z
      .number()
      .positive()
      .max(100)
      .optional()
      .default(100),
    weeklyPaceWorkingDays: WeeklyPaceWorkingDaysSchema,
    weeklyPaceSmoothingMinutes: WeeklyPaceSmoothingMinutesSchema.optional().default(30),
    claudeSidecarEnabled: z.boolean().optional().default(false),
    claudeSidecarBaseUrl: z.string().trim().min(1).optional().default("http://127.0.0.1:8317"),
    claudeSidecarApiKeyConfigured: z.boolean().optional().default(false),
    claudeSidecarModelPrefixes: RequiredSidecarModelPrefixesSchema.optional().default([
      { prefix: "claude", strip: false },
      { prefix: "cp-", strip: true },
      { prefix: "cp_", strip: true },
    ]),
    claudeSidecarFullModels: SidecarFullModelsSchema.optional().default([]),
    claudeSidecarConnectTimeoutSeconds: z.number().positive().optional().default(8),
    claudeSidecarRequestTimeoutSeconds: z.number().positive().optional().default(600),
    claudeSidecarModelsCacheTtlSeconds: z.number().nonnegative().optional().default(60),
    claudeSidecarLastHealthStatus: z.string().nullable().optional().default(null),
    claudeSidecarLastHealthMessage: z.string().nullable().optional().default(null),
    claudeSidecarLastCheckedAt: z.string().datetime({ offset: true }).nullable().optional().default(null),
    claudeSidecarLastModelCount: z.number().int().nonnegative().nullable().optional().default(null),
    claudeSidecarManagementKeyConfigured: z.boolean().optional().default(false),
    claudeSidecarQuotaPollIntervalSeconds: z.number().positive().optional().default(60),
    claudeSidecarAuthPlans: z.array(ClaudeSidecarAuthPlanSchema).optional().default([]),
    claudeSidecarUsagePollIntervalSeconds: z.number().positive().optional().default(15),
    claudeSidecarUsageQueueBatchSize: z.number().int().positive().optional().default(100),
    claudeSidecarUsageCollectionEnabled: z.boolean().optional().default(true),
    claudeSidecarDefaultReasoningEffort: SidecarDefaultReasoningEffortSchema,
    openrouterSidecarEnabled: z.boolean().optional().default(false),
    openrouterSidecarBaseUrl: z.string().trim().min(1).optional().default("https://openrouter.ai/api/v1"),
    openrouterSidecarApiKeyConfigured: z.boolean().optional().default(false),
    openrouterSidecarModelPrefixes: SidecarModelPrefixesSchema.optional().default([]),
    openrouterSidecarFullModels: SidecarFullModelsSchema.optional().default([]),
    openrouterSidecarConnectTimeoutSeconds: z.number().positive().optional().default(8),
    openrouterSidecarRequestTimeoutSeconds: z.number().positive().optional().default(600),
    openrouterSidecarModelsCacheTtlSeconds: z.number().nonnegative().optional().default(60),
    openrouterSidecarLastHealthStatus: z.string().nullable().optional().default(null),
    openrouterSidecarLastHealthMessage: z.string().nullable().optional().default(null),
    openrouterSidecarLastCheckedAt: z.string().datetime({ offset: true }).nullable().optional().default(null),
    openrouterSidecarLastModelCount: z.number().int().nonnegative().nullable().optional().default(null),
    openrouterSidecarDefaultReasoningEffort: SidecarDefaultReasoningEffortSchema,
    openaiCompatEndpoints: z.array(OpenAICompatEndpointResponseSchema).optional().default([]),
    orcarouterSidecarEnabled: z.boolean().optional().default(false),
    orcarouterSidecarBaseUrl: z.string().trim().min(1).optional().default("https://api.orcarouter.ai/v1"),
    orcarouterSidecarApiKeyConfigured: z.boolean().optional().default(false),
    orcarouterSidecarModelPrefixes: SidecarModelPrefixesSchema.optional().default([
      { prefix: "orcarouter/", strip: false },
    ]),
    orcarouterSidecarFullModels: SidecarFullModelsSchema.optional().default([]),
    orcarouterSidecarConnectTimeoutSeconds: z.number().positive().optional().default(8),
    orcarouterSidecarRequestTimeoutSeconds: z.number().positive().optional().default(600),
    orcarouterSidecarModelsCacheTtlSeconds: z.number().nonnegative().optional().default(60),
    orcarouterSidecarLastHealthStatus: z.string().nullable().optional().default(null),
    orcarouterSidecarLastHealthMessage: z.string().nullable().optional().default(null),
    orcarouterSidecarLastCheckedAt: z.string().datetime({ offset: true }).nullable().optional().default(null),
    orcarouterSidecarLastModelCount: z.number().int().nonnegative().nullable().optional().default(null),
    orcarouterSidecarDefaultReasoningEffort: SidecarDefaultReasoningEffortSchema,
    omnirouteSidecarEnabled: z.boolean().optional().default(false),
    omnirouteSidecarBaseUrl: z.string().trim().min(1).optional().default("http://127.0.0.1:20128/v1"),
    omnirouteSidecarApiKeyConfigured: z.boolean().optional().default(false),
    omnirouteSidecarModelPrefixes: SidecarModelPrefixesSchema.optional().default([]),
    omnirouteSidecarFullModels: SidecarFullModelsSchema.optional().default([]),
    omnirouteSidecarSelectedModels: SidecarFullModelsSchema.optional().default([]),
    omnirouteSidecarConnectTimeoutSeconds: z.number().positive().optional().default(8),
    omnirouteSidecarRequestTimeoutSeconds: z.number().positive().optional().default(600),
    omnirouteSidecarModelsCacheTtlSeconds: z.number().nonnegative().optional().default(60),
    omnirouteSidecarLastHealthStatus: z.string().nullable().optional().default(null),
    omnirouteSidecarLastHealthMessage: z.string().nullable().optional().default(null),
    omnirouteSidecarLastCheckedAt: z.string().datetime({ offset: true }).nullable().optional().default(null),
    omnirouteSidecarLastModelCount: z.number().int().nonnegative().nullable().optional().default(null),
    omnirouteSidecarDefaultReasoningEffort: SidecarDefaultReasoningEffortSchema,
    ollamaSidecarEnabled: z.boolean().optional().default(false),
    ollamaSidecarBaseUrl: z.string().trim().min(1).optional().default("https://ollama.com"),
    ollamaSidecarApiKeyConfigured: z.boolean().optional().default(false),
    ollamaSidecarModelPrefixes: SidecarModelPrefixesSchema.optional().default([]),
    ollamaSidecarFullModels: SidecarFullModelsSchema.optional().default([]),
    ollamaSidecarConnectTimeoutSeconds: z.number().positive().optional().default(8),
    ollamaSidecarRequestTimeoutSeconds: z.number().positive().optional().default(600),
    ollamaSidecarModelsCacheTtlSeconds: z.number().nonnegative().optional().default(60),
    ollamaSidecarLastHealthStatus: z.string().nullable().optional().default(null),
    ollamaSidecarLastHealthMessage: z.string().nullable().optional().default(null),
    ollamaSidecarLastCheckedAt: z.string().datetime({ offset: true }).nullable().optional().default(null),
    ollamaSidecarLastModelCount: z.number().int().nonnegative().nullable().optional().default(null),
    ollamaSidecarDefaultReasoningEffort: SidecarDefaultReasoningEffortSchema,
    // Lower-cased full model -> provider key of the integration starred as the
    // model's default route; several cards may list the same model.
    sidecarFullModelStars: z.record(z.string(), z.string()).optional().default({}),
    opencodeGoSidecarEnabled: z.boolean().optional().default(false),
    opencodeGoSidecarBaseUrl: z
      .string()
      .trim()
      .min(1)
      .optional()
      .default("https://opencode.ai/zen/go/v1"),
    opencodeGoSidecarApiKeyConfigured: z.boolean().optional().default(false),
    // The server seeds `opencode-go/` on a fresh install only; existing
    // deployments get an empty list so the operator opts in and a prefix
    // collision can be reported before anything is persisted. The dashboard
    // therefore renders whatever the server sends and seeds nothing itself.
    opencodeGoSidecarModelPrefixes: SidecarModelPrefixesSchema.optional().default([]),
    opencodeGoSidecarFullModels: SidecarFullModelsSchema.optional().default([]),
    opencodeGoSidecarConnectTimeoutSeconds: z.number().positive().optional().default(8),
    opencodeGoSidecarRequestTimeoutSeconds: z.number().positive().optional().default(600),
    opencodeGoSidecarModelsCacheTtlSeconds: z.number().nonnegative().optional().default(60),
    opencodeGoSidecarLastHealthStatus: z.string().nullable().optional().default(null),
    opencodeGoSidecarLastHealthMessage: z.string().nullable().optional().default(null),
    opencodeGoSidecarLastCheckedAt: z
      .string()
      .datetime({ offset: true })
      .nullable()
      .optional()
      .default(null),
    opencodeGoSidecarLastModelCount: z.number().int().nonnegative().nullable().optional().default(null),
    dashboardLayout: DashboardLayoutSchema.optional().default(DEFAULT_DASHBOARD_LAYOUT),
    guestAccessEnabled: z.boolean().optional().default(false),
    guestPasswordConfigured: z.boolean().optional().default(false),
    limitWarmupStaggeredIdleEnabled: z.boolean().optional().default(false),
    requestLogRetentionDays: z.number().int().min(0).max(3650).optional().default(0),
    usageHistoryRetentionDays: z.number().int().min(0).max(3650).optional().default(0),
    requestLogRetentionOverrideDays: z.number().int().min(0).max(3650).nullable().optional().default(null),
    usageHistoryRetentionOverrideDays: z.number().int().min(0).max(3650).nullable().optional().default(null),
    // C2-1 timeouts: effective values (dashboard column, else environment,
    // else code default); `provenance[<snake_name>]` says which. Optional with
    // the code defaults so older backends still parse.
    // Unbounded like the backend response: an environment value the server
    // accepts must still render (the update schema below keeps the bounds).
    upstreamConnectTimeoutSeconds: z.number().optional().default(8),
    proxyRequestBudgetSeconds: z.number().optional().default(600),
    compactRequestBudgetSeconds: z.number().optional().default(180),
    compactRequestBudgetInheritedSeconds: z.number().optional(),
    transcriptionRequestBudgetSeconds: z.number().optional().default(120),
    streamIdleTimeoutSeconds: z.number().optional().default(7200),
    proxyDownstreamWebsocketIdleTimeoutSeconds: z.number().optional().default(120),
    sseKeepaliveIntervalSeconds: z.number().optional().default(10),
    // M1 stream/bridge budgets: effective values, same contract as the C2-1
    // timeouts above (optional with the code defaults, unbounded).
    httpResponsesStreamRequestBudgetSeconds: z.number().optional().default(7200),
    httpResponsesSessionBridgeRequestBudgetSeconds: z.number().optional().default(7200),
    // Optional so responses from backends that predate provenance still parse.
    provenance: z.record(z.string(), SettingProvenanceSchema).optional(),
    // C2-3 resilience toggles: effective values; `provenance[<snake_name>]`
    // says whether each comes from the dashboard, the environment or the default.
    softDrainEnabled: z.boolean().optional().default(true),
    deterministicFailoverEnabled: z.boolean().optional().default(true),
    circuitBreakerEnabled: z.boolean().optional().default(false),
    // M3 codex prewarm: effective value; `provenance[<snake_name>]` says
    // whether the dashboard, the environment or the default owns it.
    httpResponsesSessionBridgeCodexPrewarmEnabled: z.boolean().optional().default(false),
    // M2 background jobs: effective values; `provenance[<snake_name>]` says
    // which layer supplied each. `authGuardianBlockedByTopology` is true when a
    // multi-replica ring without leader election keeps the guardian idle.
    authGuardianEnabled: z.boolean().optional().default(true),
    authGuardianBlockedByTopology: z.boolean().optional().default(false),
    automationsSchedulerEnabled: z.boolean().optional().default(true),
    rateLimitResetCreditsRefreshEnabled: z.boolean().optional().default(true),
    // M5 conversation archive: effective toggle (`provenance.conversation_archive_enabled`
    // says which layer it comes from) and this replica's read-only archive
    // directory (environment-only; null for read-only guests / older backends).
    conversationArchiveEnabled: z.boolean().optional().default(false),
    conversationArchiveDir: z.string().nullable().optional().default(null),
    // end M5 conversation archive
    // R2 spool retention: effective retention of the durable HTTP bridge
    // operation spool (raw request payloads + response events) and the floor
    // the API enforces, so the card can mirror the check before saving.
    // `provenance.http_responses_session_bridge_operation_spool_retention_seconds`
    // says which layer owns the value.
    httpResponsesSessionBridgeOperationSpoolRetentionSeconds: z.number().optional().default(604800),
    httpResponsesSessionBridgeOperationSpoolRetentionFloorSeconds: z.number().optional().default(0),
    // end R2 spool retention
    version: z.number().int().min(1).optional(),
  })
  .transform((settings) => {
    const legacyProvided = settings.stickyReallocationBudgetThresholdPct !== undefined;
    const primaryProvided = settings.stickyReallocationPrimaryBudgetThresholdPct !== undefined;
    const secondaryProvided = settings.stickyReallocationSecondaryBudgetThresholdPct !== undefined;
    const omnirouteFullModels =
      settings.omnirouteSidecarFullModels.length > 0
        ? settings.omnirouteSidecarFullModels
        : settings.omnirouteSidecarSelectedModels;
    const primaryThreshold =
      settings.stickyReallocationPrimaryBudgetThresholdPct ??
      settings.stickyReallocationBudgetThresholdPct ??
      95;
    return {
      ...settings,
      stickyReallocationBudgetThresholdPct:
        settings.stickyReallocationBudgetThresholdPct ?? primaryThreshold,
      stickyReallocationPrimaryBudgetThresholdPct: primaryThreshold,
      stickyReallocationSecondaryBudgetThresholdPct:
        settings.stickyReallocationSecondaryBudgetThresholdPct ??
        settings.stickyReallocationBudgetThresholdPct ??
        100,
      __stickyReallocationBudgetThresholdPctProvided: legacyProvided,
      __stickyReallocationPrimaryBudgetThresholdPctProvided: primaryProvided,
      __stickyReallocationSecondaryBudgetThresholdPctProvided: secondaryProvided,
      omnirouteSidecarFullModels: omnirouteFullModels,
      omnirouteSidecarSelectedModels:
        settings.omnirouteSidecarSelectedModels.length > 0
          ? settings.omnirouteSidecarSelectedModels
          : omnirouteFullModels,
    };
  });

export const SettingsUpdateRequestSchema = z
  .object({
    expectedVersion: z.number().int().min(1).optional(),
    stickyThreadsEnabled: z.boolean().optional(),
    cliproxyCapacityRoutingEnabled: z.boolean().optional(),
    upstreamStreamTransport: UpstreamStreamTransportSchema.optional(),
    prohibitFastMode: z.boolean().optional(),
    httpDownstreamTransportPolicy: HttpDownstreamTransportPolicySchema.optional(),
    upstreamProxyRoutingEnabled: z.boolean().optional(),
    upstreamProxyDefaultPoolId: z.string().nullable().optional(),
    preferEarlierResetAccounts: z.boolean().optional(),
    preferEarlierResetWindow: z.enum(["primary", "secondary"]).optional(),
    showResetCreditBadges: z.boolean().optional(),
    autoRedeemResetCreditsBeforeExpiry: z.boolean().optional(),
    showResetCreditExpiryBadge: z.boolean().optional(),
    routingStrategy: RoutingStrategySchema.optional(),
    subagentAccountPreference: z.enum(["off", "parent_bound_only", "always"]).optional(),
    relativeAvailabilityPower: z.number().positive().optional(),
    relativeAvailabilityTopK: z.number().int().min(1).max(20).optional(),
    singleAccountId: z.string().nullable().optional(),
    proxyAccountResponseCreateLimit: z.number().int().min(0).nullable().optional(),
    proxyAccountStreamLimit: z.number().int().min(0).nullable().optional(),
    proxyAccountStreamRecoveryReserve: z.number().int().min(0).nullable().optional(),
    proxyApiKeyFairShareCongestionThresholdPct: z.number().int().min(0).max(100).nullable().optional(),
    // C2-2 routing/overload: tri-state like the caps (absent = unchanged,
    // null = inherit, value = store); bounds mirror the backend schema.
    proxyOverloadIsolationSeconds: z.number().int().min(0).nullable().optional(),
    proxyAccountErrorRateWeightingEnabled: z.boolean().nullable().optional(),
    proxyAccountInflightPenaltyPct: z.number().min(0).max(100).nullable().optional(),
    proxyAccountLeaseTokenWeight: z.number().min(0).nullable().optional(),
    proxyAccountLeaseTtlSeconds: z.number().positive().nullable().optional(),
    openaiCacheAffinityMaxAgeSeconds: z.number().int().positive().optional(),
    dashboardSessionTtlSeconds: z.number().int().min(3600).optional(),
    stickyReallocationBudgetThresholdPct: z.number().min(0).max(100).optional(),
    stickyReallocationPrimaryBudgetThresholdPct: z.number().min(0).max(100).optional(),
    stickyReallocationSecondaryBudgetThresholdPct: z.number().min(0).max(100).optional(),
    additionalQuotaRoutingPolicies: z
      .record(z.string(), AdditionalQuotaRoutingPolicySchema)
      .optional(),
    modelAliases: z.record(z.string(), ModelAliasPoolSchema).optional(),
    customAliasCatalog: z.record(z.string(), CustomAliasCatalogEntrySchema).optional(),
    warmupModel: z.string().trim().min(1).optional(),
    importWithoutOverwrite: z.boolean().optional(),
    totpRequiredOnLogin: z.boolean().optional(),
    totpRequiredForAdminRole: z.boolean().optional(),
    // Strict, unlike the response field: `updateSettings` parses an `unknown`
    // payload, so a fallback here would turn a typo into a policy relaxation
    // the backend would happily accept.
    localLoginPolicy: StrictLocalLoginPolicySchema.optional(),
    apiKeyAuthEnabled: z.boolean().optional(),
    hideUpstreamQuotaFromApiKeys: z.boolean().optional(),
    limitWarmupEnabled: z.boolean().optional(),
    limitWarmupWindows: LimitWarmupWindowsSchema.optional(),
    limitWarmupModel: LimitWarmupModelSchema.optional(),
    limitWarmupPrompt: LimitWarmupPromptSchema.optional(),
    limitWarmupCooldownSeconds: z.number().int().min(60).optional(),
    limitWarmupExhaustedThresholdPercent: z.number().nonnegative().max(100).optional(),
    limitWarmupIdleThresholdPercent: z.number().positive().max(100).optional(),
    limitWarmupMinAvailablePercent: z.number().positive().max(100).optional(),
    weeklyPaceWorkingDays: WeeklyPaceWorkingDaysValueSchema.optional(),
    weeklyPaceSmoothingMinutes: WeeklyPaceSmoothingMinutesSchema.optional(),
    claudeSidecarEnabled: z.boolean().optional(),
    claudeSidecarBaseUrl: z.string().trim().min(1).max(2048).optional(),
    claudeSidecarApiKey: z.string().trim().max(4096).optional(),
    claudeSidecarClearApiKey: z.boolean().optional(),
    claudeSidecarModelPrefixes: RequiredSidecarModelPrefixesSchema.optional(),
    claudeSidecarFullModels: SidecarFullModelsSchema.optional(),
    claudeSidecarConnectTimeoutSeconds: z.number().positive().optional(),
    claudeSidecarRequestTimeoutSeconds: z.number().positive().optional(),
    claudeSidecarModelsCacheTtlSeconds: z.number().nonnegative().optional(),
    claudeSidecarManagementKey: z.string().trim().max(4096).optional(),
    claudeSidecarClearManagementKey: z.boolean().optional(),
    claudeSidecarQuotaPollIntervalSeconds: z.number().positive().optional(),
    claudeSidecarAuthPlans: z.array(ClaudeSidecarAuthPlanSchema).optional(),
    claudeSidecarUsagePollIntervalSeconds: z.number().positive().optional(),
    claudeSidecarUsageQueueBatchSize: z.number().int().positive().max(1000).optional(),
    claudeSidecarUsageCollectionEnabled: z.boolean().optional(),
    claudeSidecarDefaultReasoningEffort: SidecarReasoningEffortSchema.nullable().optional(),
    openrouterSidecarEnabled: z.boolean().optional(),
    openrouterSidecarBaseUrl: z.string().trim().min(1).max(2048).optional(),
    openrouterSidecarApiKey: z.string().trim().max(4096).optional(),
    openrouterSidecarClearApiKey: z.boolean().optional(),
    openrouterSidecarModelPrefixes: SidecarModelPrefixesSchema.optional(),
    openrouterSidecarFullModels: SidecarFullModelsSchema.optional(),
    openrouterSidecarConnectTimeoutSeconds: z.number().positive().optional(),
    openrouterSidecarRequestTimeoutSeconds: z.number().positive().optional(),
    openrouterSidecarModelsCacheTtlSeconds: z.number().nonnegative().optional(),
    openrouterSidecarDefaultReasoningEffort: SidecarReasoningEffortSchema.nullable().optional(),
    openaiCompatEndpoints: z.array(OpenAICompatEndpointUpdateSchema).max(32).optional(),
    orcarouterSidecarEnabled: z.boolean().optional(),
    orcarouterSidecarBaseUrl: z.string().trim().min(1).max(2048).optional(),
    orcarouterSidecarApiKey: z.string().trim().max(4096).optional(),
    orcarouterSidecarClearApiKey: z.boolean().optional(),
    orcarouterSidecarModelPrefixes: SidecarModelPrefixesSchema.optional(),
    orcarouterSidecarFullModels: SidecarFullModelsSchema.optional(),
    orcarouterSidecarConnectTimeoutSeconds: z.number().positive().optional(),
    orcarouterSidecarRequestTimeoutSeconds: z.number().positive().optional(),
    orcarouterSidecarModelsCacheTtlSeconds: z.number().nonnegative().optional(),
    orcarouterSidecarDefaultReasoningEffort: SidecarReasoningEffortSchema.nullable().optional(),
    omnirouteSidecarEnabled: z.boolean().optional(),
    omnirouteSidecarBaseUrl: z.string().trim().min(1).max(2048).optional(),
    omnirouteSidecarApiKey: z.string().trim().max(4096).optional(),
    omnirouteSidecarClearApiKey: z.boolean().optional(),
    omnirouteSidecarModelPrefixes: SidecarModelPrefixesSchema.optional(),
    omnirouteSidecarFullModels: SidecarFullModelsSchema.optional(),
    omnirouteSidecarSelectedModels: SidecarFullModelsSchema.optional(),
    omnirouteSidecarConnectTimeoutSeconds: z.number().positive().optional(),
    omnirouteSidecarRequestTimeoutSeconds: z.number().positive().optional(),
    omnirouteSidecarModelsCacheTtlSeconds: z.number().nonnegative().optional(),
    omnirouteSidecarDefaultReasoningEffort: SidecarReasoningEffortSchema.nullable().optional(),
    ollamaSidecarEnabled: z.boolean().optional(),
    ollamaSidecarBaseUrl: z.string().trim().min(1).max(2048).optional(),
    ollamaSidecarApiKey: z.string().trim().max(4096).optional(),
    ollamaSidecarClearApiKey: z.boolean().optional(),
    ollamaSidecarModelPrefixes: SidecarModelPrefixesSchema.optional(),
    ollamaSidecarFullModels: SidecarFullModelsSchema.optional(),
    ollamaSidecarConnectTimeoutSeconds: z.number().positive().optional(),
    ollamaSidecarRequestTimeoutSeconds: z.number().positive().optional(),
    ollamaSidecarModelsCacheTtlSeconds: z.number().nonnegative().optional(),
    ollamaSidecarDefaultReasoningEffort: SidecarReasoningEffortSchema.nullable().optional(),
    opencodeGoSidecarEnabled: z.boolean().optional(),
    opencodeGoSidecarBaseUrl: z.string().trim().min(1).max(2048).optional(),
    opencodeGoSidecarApiKey: z.string().trim().max(4096).optional(),
    opencodeGoSidecarClearApiKey: z.boolean().optional(),
    opencodeGoSidecarModelPrefixes: SidecarModelPrefixesSchema.optional(),
    opencodeGoSidecarFullModels: SidecarFullModelsSchema.optional(),
    opencodeGoSidecarConnectTimeoutSeconds: z.number().positive().optional(),
    opencodeGoSidecarRequestTimeoutSeconds: z.number().positive().optional(),
    opencodeGoSidecarModelsCacheTtlSeconds: z.number().nonnegative().optional(),
    guestAccessEnabled: z.boolean().optional(),
    dashboardLayout: DashboardLayoutUpdateSchema.optional(),
    limitWarmupStaggeredIdleEnabled: z.boolean().optional(),
    // Tri-state overrides: absent = unchanged, null = clear (inherit env
    // alias), value = store the override.
    requestLogRetentionOverrideDays: z.number().int().min(0).max(3650).nullable().optional(),
    usageHistoryRetentionOverrideDays: z.number().int().min(0).max(3650).nullable().optional(),
    // Tri-state star map: absent = keep the stored stars, present = replace.
    // The 256-entry cap is the server's; zod records have no size check.
    sidecarFullModelStars: z.record(z.string(), z.string()).optional(),
    // C2-3 resilience toggles: tri-state (omitted = unchanged, null = reset to
    // inherited, boolean = dashboard value).
    softDrainEnabled: z.boolean().nullable().optional(),
    deterministicFailoverEnabled: z.boolean().nullable().optional(),
    circuitBreakerEnabled: z.boolean().nullable().optional(),
    // M3 codex prewarm: tri-state (omitted = unchanged, null = reset to
    // inherited, boolean = dashboard value).
    httpResponsesSessionBridgeCodexPrewarmEnabled: z.boolean().nullable().optional(),
    // M2 background jobs: tri-state like the resilience toggles.
    authGuardianEnabled: z.boolean().nullable().optional(),
    automationsSchedulerEnabled: z.boolean().nullable().optional(),
    rateLimitResetCreditsRefreshEnabled: z.boolean().nullable().optional(),
    // M5 conversation archive: tri-state (omitted = unchanged, null = reset to
    // inherited, boolean = dashboard value). The card only sends `true` after
    // the confirmation dialog.
    conversationArchiveEnabled: z.boolean().nullable().optional(),
    // end M5 conversation archive
    // R2 spool retention: tri-state (omitted = unchanged, null = reset to
    // inherited, value = dashboard value in seconds). The replay floor is
    // enforced by the backend against the effective values.
    httpResponsesSessionBridgeOperationSpoolRetentionSeconds: z
      .number()
      .positive()
      .max(315360000)
      .nullable()
      .optional(),
    // end R2 spool retention
    // C2-1 timeouts, tri-state like the caps: absent = unchanged, null = clear
    // (inherit environment / default), value = store. Cross-field invariants
    // are enforced by the backend against the effective values.
    upstreamConnectTimeoutSeconds: z.number().positive().max(86400).nullable().optional(),
    proxyRequestBudgetSeconds: z.number().positive().max(86400).nullable().optional(),
    compactRequestBudgetSeconds: z.number().positive().max(86400).nullable().optional(),
    transcriptionRequestBudgetSeconds: z.number().positive().max(86400).nullable().optional(),
    streamIdleTimeoutSeconds: z.number().positive().max(86400).nullable().optional(),
    proxyDownstreamWebsocketIdleTimeoutSeconds: z.number().positive().max(86400).nullable().optional(),
    sseKeepaliveIntervalSeconds: z.number().min(0).max(86400).nullable().optional(),
    // M1 stream/bridge budgets: tri-state like the C2-1 timeouts.
    httpResponsesStreamRequestBudgetSeconds: z.number().positive().max(86400).nullable().optional(),
    httpResponsesSessionBridgeRequestBudgetSeconds: z.number().positive().max(86400).nullable().optional(),
  })
  .superRefine((settings, ctx) => {
    if (
      settings.proxyAccountStreamLimit !== undefined &&
      settings.proxyAccountStreamLimit !== null &&
      settings.proxyAccountStreamLimit > 0 &&
      settings.proxyAccountStreamRecoveryReserve !== undefined &&
      settings.proxyAccountStreamRecoveryReserve !== null &&
      settings.proxyAccountStreamRecoveryReserve > settings.proxyAccountStreamLimit
    ) {
      ctx.addIssue({
        code: "custom",
        path: ["proxyAccountStreamRecoveryReserve"],
        message: "proxyAccountStreamRecoveryReserve must not exceed proxyAccountStreamLimit",
      });
    }
    if (
      settings.requestLogRetentionOverrideDays !== undefined &&
      settings.requestLogRetentionOverrideDays !== null &&
      settings.requestLogRetentionOverrideDays !== 0 &&
      settings.requestLogRetentionOverrideDays < 30
    ) {
      ctx.addIssue({
        code: "custom",
        path: ["requestLogRetentionOverrideDays"],
        message: "request_log_retention_override_days must be 0 (disabled) or >= 30",
      });
    }
    if (
      settings.usageHistoryRetentionOverrideDays !== undefined &&
      settings.usageHistoryRetentionOverrideDays !== null &&
      settings.usageHistoryRetentionOverrideDays !== 0 &&
      settings.usageHistoryRetentionOverrideDays < 45
    ) {
      ctx.addIssue({
        code: "custom",
        path: ["usageHistoryRetentionOverrideDays"],
        message: "usage_history_retention_override_days must be 0 (disabled) or >= 45",
      });
    }
  });

export const ClaudeSidecarModelSummarySchema = z.object({
  id: z.string(),
  created: z.number().int().nullable().optional(),
  ownedBy: z.string().nullable().optional(),
});

export const ClaudeSidecarStatusResponseSchema = z.object({
  enabled: z.boolean(),
  configured: z.boolean(),
  status: ClaudeSidecarStatusValueSchema,
  message: z.string().nullable().optional(),
  baseUrl: z.string(),
  modelCount: z.number().int().nonnegative().nullable().optional(),
  lastCheckedAt: z.string().datetime({ offset: true }).nullable().optional(),
});
export const ClaudeSidecarTestResponseSchema = ClaudeSidecarStatusResponseSchema.extend({
  models: z.array(ClaudeSidecarModelSummarySchema).default([]),
});
export const ClaudeSidecarModelsResponseSchema = z.object({
  models: z.array(ClaudeSidecarModelSummarySchema).default([]),
});

const OpenRouterSidecarStatusValueSchema = ThirdPartySidecarStatusValueSchema;

export const OpenRouterSidecarModelSummarySchema = z.object({
  id: z.string(),
  created: z.number().int().nullable().optional(),
  ownedBy: z.string().nullable().optional(),
});

export const OpenRouterSidecarStatusResponseSchema = z.object({
  enabled: z.boolean(),
  configured: z.boolean(),
  status: OpenRouterSidecarStatusValueSchema,
  message: z.string().nullable().optional(),
  baseUrl: z.string(),
  modelCount: z.number().int().nonnegative().nullable().optional(),
  lastCheckedAt: z.string().datetime({ offset: true }).nullable().optional(),
});

export const OpenRouterSidecarTestResponseSchema = OpenRouterSidecarStatusResponseSchema.extend({
  models: z.array(OpenRouterSidecarModelSummarySchema).default([]),
});

export const OpenRouterSidecarModelsResponseSchema = z.object({
  models: z.array(OpenRouterSidecarModelSummarySchema).default([]),
});

export const OpenAICompatModelSummarySchema = z.object({
  id: z.string(),
  created: z.number().int().nullable().optional(),
  ownedBy: z.string().nullable().optional(),
});

export const OpenAICompatStatusResponseSchema = z.object({
  id: z.string().uuid(),
  name: z.string(),
  enabled: z.boolean(),
  configured: z.boolean(),
  status: ThirdPartySidecarStatusValueSchema,
  message: z.string().nullable().optional(),
  baseUrl: z.string(),
  modelCount: z.number().int().nonnegative().nullable().optional(),
  lastCheckedAt: z.string().datetime({ offset: true }).nullable().optional(),
});

export const OpenAICompatTestResponseSchema = OpenAICompatStatusResponseSchema.extend({
  models: z.array(OpenAICompatModelSummarySchema).default([]),
});

export const OpenAICompatModelsResponseSchema = z.object({
  models: z.array(OpenAICompatModelSummarySchema).default([]),
});

const OrcaRouterSidecarStatusValueSchema = ThirdPartySidecarStatusValueSchema;

export const OrcaRouterSidecarModelSummarySchema = z.object({
  id: z.string(),
  created: z.number().int().nullable().optional(),
  ownedBy: z.string().nullable().optional(),
});

export const OrcaRouterSidecarStatusResponseSchema = z.object({
  enabled: z.boolean(),
  configured: z.boolean(),
  status: OrcaRouterSidecarStatusValueSchema,
  message: z.string().nullable().optional(),
  baseUrl: z.string(),
  modelCount: z.number().int().nonnegative().nullable().optional(),
  lastCheckedAt: z.string().datetime({ offset: true }).nullable().optional(),
});

export const OrcaRouterSidecarTestResponseSchema = OrcaRouterSidecarStatusResponseSchema.extend({
  models: z.array(OrcaRouterSidecarModelSummarySchema).default([]),
});

export const OrcaRouterSidecarModelsResponseSchema = z.object({
  models: z.array(OrcaRouterSidecarModelSummarySchema).default([]),
});

const OmniRouteSidecarStatusValueSchema = ThirdPartySidecarStatusValueSchema;

export const OmniRouteSidecarModelSummarySchema = z.object({
  id: z.string(),
  created: z.number().int().nullable().optional(),
  ownedBy: z.string().nullable().optional(),
});

export const OmniRouteSidecarStatusResponseSchema = z.object({
  enabled: z.boolean(),
  configured: z.boolean(),
  status: OmniRouteSidecarStatusValueSchema,
  message: z.string().nullable().optional(),
  baseUrl: z.string(),
  modelCount: z.number().int().nonnegative().nullable().optional(),
  lastCheckedAt: z.string().datetime({ offset: true }).nullable().optional(),
});

export const OmniRouteSidecarTestResponseSchema = OmniRouteSidecarStatusResponseSchema.extend({
  models: z.array(OmniRouteSidecarModelSummarySchema).default([]),
});

export const OmniRouteSidecarModelsResponseSchema = z.object({
  models: z.array(OmniRouteSidecarModelSummarySchema).default([]),
});

export const OllamaSidecarModelSummarySchema = z.object({
  id: z.string(),
  created: z.number().int().nullable().optional(),
  ownedBy: z.string().nullable().optional(),
});

/**
 * Wire protocol the backend advertises for a discovered OpenCode Go model.
 *
 * OpenCode Go serves models on `/chat/completions`, `/messages`, and
 * `/responses`. `"unknown"` is a real value the backend sends for an id the
 * live listing returned but the pinned docs map does not classify - it is not
 * an absence, and it is never treated as a usable default.
 *
 * Mirrors `OpenCodeGoSidecarModelSummary.protocol` in the backend contract.
 */
export const OpenCodeGoSidecarProtocolSchema = z.enum([
  "chat_completions",
  "messages",
  "responses",
  "unknown",
]);

export const OpenCodeGoSidecarModelSummarySchema = z.object({
  id: z.string(),
  created: z.number().int().nullable().optional(),
  ownedBy: z.string().nullable().optional(),
  /** Upstream endpoint this model id is served on. */
  protocol: OpenCodeGoSidecarProtocolSchema.optional().default("unknown"),
  /**
   * Whether this build can dispatch the model. True only for
   * `chat_completions` at the current milestone; `protocol: "unknown"` is
   * always false.
   *
   * Defaulting to false keeps an older backend that omits the field from
   * silently offering models it cannot route.
   */
  supported: z.boolean().optional().default(false),
});

export const OpenCodeGoSidecarStatusResponseSchema = z.object({
  enabled: z.boolean(),
  configured: z.boolean(),
  status: ThirdPartySidecarStatusValueSchema,
  message: z.string().nullable().optional(),
  baseUrl: z.string(),
  modelCount: z.number().int().nonnegative().nullable().optional(),
  lastCheckedAt: z.string().datetime({ offset: true }).nullable().optional(),
});

export const OpenCodeGoSidecarTestResponseSchema = OpenCodeGoSidecarStatusResponseSchema.extend({
  models: z.array(OpenCodeGoSidecarModelSummarySchema).default([]),
});

export const OpenCodeGoSidecarModelsResponseSchema = z.object({
  models: z.array(OpenCodeGoSidecarModelSummarySchema).default([]),
});

export const OllamaSidecarStatusResponseSchema = z.object({
  enabled: z.boolean(),
  configured: z.boolean(),
  status: ThirdPartySidecarStatusValueSchema,
  message: z.string().nullable().optional(),
  baseUrl: z.string(),
  modelCount: z.number().int().nonnegative().nullable().optional(),
  lastCheckedAt: z.string().datetime({ offset: true }).nullable().optional(),
});

export const OllamaSidecarTestResponseSchema = OllamaSidecarStatusResponseSchema.extend({
  models: z.array(OllamaSidecarModelSummarySchema).default([]),
});

export const OllamaSidecarModelsResponseSchema = z.object({
  models: z.array(OllamaSidecarModelSummarySchema).default([]),
});

const ClaudeSidecarQuotaStatusSchema = z.enum([
  "healthy",
  "unauthorized",
  "unreachable",
  "error",
  "unknown",
  "disabled",
  "not_configured",
]);

export const ClaudeSidecarQuotaAuthSchema = z.object({
  name: z.string(),
  excludedModels: z.array(z.string()).default([]),
  excludedModelsState: ExcludedModelsStateSchema.default("unreadable"),
  authIndex: z.string().nullable().optional(),
  email: z.string().nullable().optional(),
  status: z.string().nullable().optional(),
  quotaExceeded: z.boolean().default(false),
  nextRecoverAt: z.string().datetime({ offset: true }).nullable().optional(),
  modelsExceeded: z.array(z.string()).default([]),
  success: z.number().int().nonnegative().default(0),
  failed: z.number().int().nonnegative().default(0),
  planType: z.string().nullable().optional(),
  usageSource: z.string().nullable().optional(),
  primaryRemainingPercent: z.number().nullable().optional(),
  secondaryRemainingPercent: z.number().nullable().optional(),
  primaryUsedTokens: z.number().int().nonnegative().nullable().optional(),
  secondaryUsedTokens: z.number().int().nonnegative().nullable().optional(),
  primaryTokenBudget: z.number().int().positive().nullable().optional(),
  secondaryTokenBudget: z.number().int().positive().nullable().optional(),
  resetAtPrimary: z.string().datetime({ offset: true }).nullable().optional(),
  resetAtSecondary: z.string().datetime({ offset: true }).nullable().optional(),
  confidence: z.string().nullable().optional(),
});

export const ClaudeSidecarQuotaResponseSchema = z.object({
  status: ClaudeSidecarQuotaStatusSchema,
  message: z.string().nullable().optional(),
  checkedAt: z.string().datetime({ offset: true }).nullable().optional(),
  accounts: z.array(ClaudeSidecarQuotaAuthSchema).default([]),
});

export const ClaudeSidecarRoutingStrategySchema = z.enum([
  "round_robin",
  "fill_first",
  "weighted_round_robin",
]);
export const ClaudeSidecarRoutingStatusSchema = z.enum([
  "healthy",
  "disabled",
  "not_configured",
  "unreachable",
  "unauthorized",
  "error",
]);
export const ClaudeSidecarRoutingAccountSchema = z.object({
  name: z.string(),
  authIndex: z.string().nullable().optional(),
  email: z.string().nullable().optional(),
  priority: z.number().int().default(0),
  paused: z.boolean().default(false),
  excludedModels: z.array(z.string()).default([]),
  excludedModelsState: ExcludedModelsStateSchema.default("unreadable"),
});
export const ClaudeSidecarRoutingResponseSchema = z.object({
  status: ClaudeSidecarRoutingStatusSchema,
  message: z.string().nullable().optional(),
  strategy: ClaudeSidecarRoutingStrategySchema.nullable().optional(),
  sessionAffinity: z.boolean().nullable().optional(),
  accounts: z.array(ClaudeSidecarRoutingAccountSchema).default([]),
  savedAccount: ClaudeSidecarRoutingAccountSchema.nullable().optional(),
});

export const CliproxyAccountsStatusSchema = z.enum([
  "healthy",
  "not_configured",
  "unauthorized",
  "unreachable",
  "error",
]);
export const CliproxyQuotaWindowSchema = z.object({
  id: z.string(),
  label: z.string(),
  kind: z.string(),
  percentRemaining: z.number(),
  resetsAt: z.string().datetime({ offset: true }).nullable().optional(),
});
export const CliproxyCredentialSchema = z.object({
  name: z.string(),
  authIndex: z.string().nullable().optional(),
  email: z.string().nullable().optional(),
  provider: z.string(),
  health: z.string(),
  disabled: z.boolean().default(false),
  unavailable: z.boolean().default(false),
  quotaExceeded: z.boolean().default(false),
  prefix: z.string().nullable().optional(),
  weight: z.number().int().nullable().optional(),
  priority: z.number().int().nullable().optional(),
  excludedModels: z.array(z.string()).default([]),
  excludedModelsState: ExcludedModelsStateSchema.default("unreadable"),
  models: z.array(z.string()).default([]),
  modelsError: z.string().nullable().optional(),
  quotaWindows: z.array(CliproxyQuotaWindowSchema).default([]),
  prepaidCredits: z.number().int().nullable().optional(),
  usageTokens: z.number().int().nonnegative().nullable().optional(),
  usageRequests: z.number().int().nonnegative().nullable().optional(),
});
export const CliproxyCredentialFieldsUpdateSchema = z.object({
  weight: z.number().int().nullable().optional(),
  priority: z.number().int().nullable().optional(),
  excludedModels: z.array(z.string()).optional(),
  prefix: z.string().optional(),
});
export const CliproxyCredentialFieldsResponseSchema = z.object({
  name: z.string(),
  prefix: z.string().nullable().optional(),
  weight: z.number().int().nullable().optional(),
  priority: z.number().int().nullable().optional(),
  excludedModels: z.array(z.string()).default([]),
  excludedModelsState: ExcludedModelsStateSchema.default("unreadable"),
  disabled: z.boolean(),
});
export const CliproxyCredentialStatusUpdateSchema = z.object({
  disabled: z.boolean(),
  confirm: z.boolean(),
});
export const CliproxyCredentialStatusResponseSchema = z.object({
  name: z.string(),
  disabled: z.boolean(),
});
export const CliproxyProviderCredentialsSchema = z.object({
  provider: z.string(),
  credentials: z.array(CliproxyCredentialSchema).default([]),
});
export const CliproxyApiKeyModelSchema = z.object({
  name: z.string(),
  alias: z.string(),
});
export const CliproxyApiKeyAccountSchema = z.object({
  id: z.string(),
  kind: z.string(),
  index: z.number().int(),
  name: z.string(),
  group: z.string().nullable().optional(),
  baseUrl: z.string(),
  disabled: z.boolean().nullable().optional(),
  supportsDisable: z.boolean(),
  hasApiKey: z.boolean(),
  keyCount: z.number().int().optional(),
  models: z.array(CliproxyApiKeyModelSchema).default([]),
  discoveredModels: z.array(z.string()).default([]),
  modelsError: z.string().nullable().optional(),
  authIndex: z.string().nullable().optional(),
  prefix: z.string().nullable().optional(),
  supportPromptCacheKey: z.boolean().nullable().optional(),
});
export const CliproxyAccountsResponseSchema = z.object({
  status: CliproxyAccountsStatusSchema,
  message: z.string().nullable().optional(),
  providers: z.array(CliproxyProviderCredentialsSchema).default([]),
  apiKeys: z.array(CliproxyApiKeyAccountSchema).default([]),
  apiKeysMessage: z.string().nullable().optional(),
  sharedModelIds: z.array(z.string()).default([]),
});
export const CliproxyApiKeyWriteRequestSchema = z.object({
  kind: z.string(),
  name: z.string().nullable().optional(),
  baseUrl: z.string(),
  apiKey: z.string().nullable().optional(),
  models: z.array(z.string()).optional(),
  disabled: z.boolean().nullable().optional(),
  accountId: z.string().optional(),
  prefix: z.string().optional(),
  supportPromptCacheKey: z.boolean().optional(),
});
export const CliproxyApiKeyDeleteRequestSchema = z.object({
  confirm: z.boolean(),
  accountId: z.string(),
});
export const CliproxyApiKeyDeleteResponseSchema = z.object({
  kind: z.string(),
  index: z.number().int(),
  deleted: z.boolean(),
});
export const CliproxyCatalogModelRequestSchema = z.object({
  model: z.string(),
});
export const CliproxyCatalogModelResponseSchema = z.object({
  model: z.string(),
  fullModels: z.array(z.string()).default([]),
});
export const CliproxyOauthMethodSchema = z.enum(["browser", "device"]);
export const CliproxyOauthStatusSchema = z.enum(["pending", "success", "error"]);
export const CliproxyRefreshStatusSchema = z.enum(["pending", "ok", "error"]);
export const CliproxyOauthProviderOptionSchema = z.object({
  provider: z.string(),
  method: CliproxyOauthMethodSchema,
});
export const CliproxyOauthProvidersResponseSchema = z.object({
  providers: z.array(CliproxyOauthProviderOptionSchema).default([]),
});
export const CliproxyOauthStartResponseSchema = z.object({
  state: z.string(),
  provider: z.string(),
  method: CliproxyOauthMethodSchema,
  authorizationUrl: z.string().nullish(),
  verificationUrl: z.string().nullish(),
  userCode: z.string().nullish(),
  intervalSeconds: z.number().int(),
  expiresInSeconds: z.number().int().nullish(),
});
export const CliproxyOauthStatusResponseSchema = z.object({
  status: CliproxyOauthStatusSchema,
  errorMessage: z.string().nullish(),
});
export const CliproxyOauthCancelResponseSchema = z.object({
  status: z.literal("ok"),
  cancelled: z.boolean(),
});
export const CliproxyOauthCallbackRequestSchema = z.object({
  provider: z.string(),
  state: z.string(),
  callbackUrl: z.string(),
});
export const CliproxyOauthCallbackResponseSchema = z.object({
  status: CliproxyOauthStatusSchema,
  errorMessage: z.string().nullish(),
});
export const CliproxyCredentialRefreshResponseSchema = z.object({
  name: z.string(),
  status: CliproxyRefreshStatusSchema,
  message: z.string().nullish(),
});
export const CliproxyCredentialDeleteRequestSchema = z.object({
  confirm: z.boolean(),
});
export const CliproxyCredentialDeleteResponseSchema = z.object({
  name: z.string(),
  disabled: z.boolean(),
  deleted: z.boolean(),
});
export const CliproxyCredentialUploadRequestSchema = z.object({
  name: z.string(),
  document: z.string(),
});
export const CliproxyCredentialUploadResponseSchema = z.object({
  name: z.string(),
  provider: z.string(),
  prefix: z.string().nullish(),
});
export const CliproxyOauthStateSchema = z.object({
  provider: z.string().nullable(),
  state: z.string().nullable(),
  status: z.enum(["idle", "starting", "pending", "success", "error"]),
  method: CliproxyOauthMethodSchema.nullable(),
  authorizationUrl: z.string().nullable(),
  verificationUrl: z.string().nullable(),
  userCode: z.string().nullable(),
  intervalSeconds: z.number().int().nullable(),
  expiresInSeconds: z.number().int().nullable(),
  errorMessage: z.string().nullable(),
});
export type CliproxyCredential = z.infer<typeof CliproxyCredentialSchema>;
export type CliproxyApiKeyAccount = z.infer<typeof CliproxyApiKeyAccountSchema>;
export type CliproxyAccountsResponse = z.infer<typeof CliproxyAccountsResponseSchema>;
export type CliproxyCredentialFieldsUpdate = z.infer<typeof CliproxyCredentialFieldsUpdateSchema>;
export type CliproxyCredentialStatusUpdate = z.infer<typeof CliproxyCredentialStatusUpdateSchema>;
export type CliproxyRefreshStatus = z.infer<typeof CliproxyRefreshStatusSchema>;
export type CliproxyOauthState = z.infer<typeof CliproxyOauthStateSchema>;
export type CliproxyOauthProvidersResponse = z.infer<typeof CliproxyOauthProvidersResponseSchema>;

type ParsedDashboardSettings = z.infer<typeof DashboardSettingsSchema>;
type StickyThresholdPresenceFlags = Pick<
  ParsedDashboardSettings,
  | "__stickyReallocationBudgetThresholdPctProvided"
  | "__stickyReallocationPrimaryBudgetThresholdPctProvided"
  | "__stickyReallocationSecondaryBudgetThresholdPctProvided"
>;
type StickyThresholdValues = Pick<
  ParsedDashboardSettings,
  | "stickyReallocationBudgetThresholdPct"
  | "stickyReallocationPrimaryBudgetThresholdPct"
  | "stickyReallocationSecondaryBudgetThresholdPct"
>;
type OpenRouterSidecarSettingsFields = Pick<
  ParsedDashboardSettings,
  | "openrouterSidecarEnabled"
  | "openrouterSidecarBaseUrl"
  | "openrouterSidecarApiKeyConfigured"
  | "openrouterSidecarModelPrefixes"
  | "openrouterSidecarFullModels"
  | "openrouterSidecarConnectTimeoutSeconds"
  | "openrouterSidecarRequestTimeoutSeconds"
  | "openrouterSidecarModelsCacheTtlSeconds"
  | "openrouterSidecarLastHealthStatus"
  | "openrouterSidecarLastHealthMessage"
  | "openrouterSidecarLastCheckedAt"
  | "openrouterSidecarLastModelCount"
  | "openrouterSidecarDefaultReasoningEffort"
>;

type OpenAICompatEndpointsFields = Pick<ParsedDashboardSettings, "openaiCompatEndpoints">;

type OrcaRouterSidecarSettingsFields = Pick<
  ParsedDashboardSettings,
  | "orcarouterSidecarEnabled"
  | "orcarouterSidecarBaseUrl"
  | "orcarouterSidecarApiKeyConfigured"
  | "orcarouterSidecarModelPrefixes"
  | "orcarouterSidecarFullModels"
  | "orcarouterSidecarConnectTimeoutSeconds"
  | "orcarouterSidecarRequestTimeoutSeconds"
  | "orcarouterSidecarModelsCacheTtlSeconds"
  | "orcarouterSidecarLastHealthStatus"
  | "orcarouterSidecarLastHealthMessage"
  | "orcarouterSidecarLastCheckedAt"
  | "orcarouterSidecarLastModelCount"
  | "orcarouterSidecarDefaultReasoningEffort"
>;

type OmniRouteSidecarSettingsFields = Pick<
  ParsedDashboardSettings,
  | "omnirouteSidecarEnabled"
  | "omnirouteSidecarBaseUrl"
  | "omnirouteSidecarApiKeyConfigured"
  | "omnirouteSidecarModelPrefixes"
  | "omnirouteSidecarFullModels"
  | "omnirouteSidecarSelectedModels"
  | "omnirouteSidecarConnectTimeoutSeconds"
  | "omnirouteSidecarRequestTimeoutSeconds"
  | "omnirouteSidecarModelsCacheTtlSeconds"
  | "omnirouteSidecarLastHealthStatus"
  | "omnirouteSidecarLastHealthMessage"
  | "omnirouteSidecarLastCheckedAt"
  | "omnirouteSidecarLastModelCount"
  | "omnirouteSidecarDefaultReasoningEffort"
>;

type OllamaSidecarSettingsFields = Pick<
  ParsedDashboardSettings,
  | "ollamaSidecarEnabled"
  | "ollamaSidecarBaseUrl"
  | "ollamaSidecarApiKeyConfigured"
  | "ollamaSidecarModelPrefixes"
  | "ollamaSidecarFullModels"
  | "ollamaSidecarConnectTimeoutSeconds"
  | "ollamaSidecarRequestTimeoutSeconds"
  | "ollamaSidecarModelsCacheTtlSeconds"
  | "ollamaSidecarLastHealthStatus"
  | "ollamaSidecarLastHealthMessage"
  | "ollamaSidecarLastCheckedAt"
  | "ollamaSidecarLastModelCount"
  | "ollamaSidecarDefaultReasoningEffort"
>;

type OpenCodeGoSidecarSettingsFields = Pick<
  ParsedDashboardSettings,
  | "opencodeGoSidecarEnabled"
  | "opencodeGoSidecarBaseUrl"
  | "opencodeGoSidecarApiKeyConfigured"
  | "opencodeGoSidecarModelPrefixes"
  | "opencodeGoSidecarFullModels"
  | "opencodeGoSidecarConnectTimeoutSeconds"
  | "opencodeGoSidecarRequestTimeoutSeconds"
  | "opencodeGoSidecarModelsCacheTtlSeconds"
  | "opencodeGoSidecarLastHealthStatus"
  | "opencodeGoSidecarLastHealthMessage"
  | "opencodeGoSidecarLastCheckedAt"
  | "opencodeGoSidecarLastModelCount"
>;

type ClaudeSidecarSettingsFields = Pick<
  ParsedDashboardSettings,
  | "claudeSidecarEnabled"
  | "claudeSidecarBaseUrl"
  | "claudeSidecarApiKeyConfigured"
  | "claudeSidecarModelPrefixes"
  | "claudeSidecarFullModels"
  | "claudeSidecarConnectTimeoutSeconds"
  | "claudeSidecarRequestTimeoutSeconds"
  | "claudeSidecarModelsCacheTtlSeconds"
  | "claudeSidecarLastHealthStatus"
  | "claudeSidecarLastHealthMessage"
  | "claudeSidecarLastCheckedAt"
  | "claudeSidecarLastModelCount"
  | "claudeSidecarManagementKeyConfigured"
  | "claudeSidecarQuotaPollIntervalSeconds"
  | "claudeSidecarAuthPlans"
  | "claudeSidecarUsagePollIntervalSeconds"
  | "claudeSidecarUsageQueueBatchSize"
  | "claudeSidecarUsageCollectionEnabled"
  | "claudeSidecarDefaultReasoningEffort"
>;

export type DashboardSettings = Omit<
  ParsedDashboardSettings,
  | keyof StickyThresholdPresenceFlags
  | keyof StickyThresholdValues
  | keyof ClaudeSidecarSettingsFields
  | keyof OpenRouterSidecarSettingsFields
  | keyof OpenAICompatEndpointsFields
  | keyof OrcaRouterSidecarSettingsFields
  | keyof OmniRouteSidecarSettingsFields
  | keyof OllamaSidecarSettingsFields
  | keyof OpenCodeGoSidecarSettingsFields
> &
  Partial<StickyThresholdPresenceFlags> &
  Partial<StickyThresholdValues> &
  Partial<ClaudeSidecarSettingsFields> &
  Partial<OpenRouterSidecarSettingsFields> &
  Partial<OpenAICompatEndpointsFields> &
  Partial<OrcaRouterSidecarSettingsFields> &
  Partial<OmniRouteSidecarSettingsFields> &
  Partial<OllamaSidecarSettingsFields> &
  Partial<OpenCodeGoSidecarSettingsFields>;
export type SettingsUpdateRequest = z.infer<typeof SettingsUpdateRequestSchema>;
export type SidecarModelPrefix = z.infer<typeof SidecarModelPrefixSchema>;
export type SidecarReasoningEffort = z.infer<typeof SidecarReasoningEffortSchema>;
export type ClaudeSidecarModelSummary = z.infer<typeof ClaudeSidecarModelSummarySchema>;
export type ClaudeSidecarStatusResponse = z.infer<typeof ClaudeSidecarStatusResponseSchema>;
export type ClaudeSidecarTestResponse = z.infer<typeof ClaudeSidecarTestResponseSchema>;
export type ClaudeSidecarModelsResponse = z.infer<typeof ClaudeSidecarModelsResponseSchema>;
export type ClaudeSidecarQuotaResponse = z.infer<typeof ClaudeSidecarQuotaResponseSchema>;
export type ClaudeSidecarQuotaAuth = z.infer<typeof ClaudeSidecarQuotaAuthSchema>;
export type ClaudeSidecarRoutingStrategy = z.infer<typeof ClaudeSidecarRoutingStrategySchema>;
export type ClaudeSidecarRoutingResponse = z.infer<typeof ClaudeSidecarRoutingResponseSchema>;
export type ClaudeSidecarRoutingAccount = z.infer<typeof ClaudeSidecarRoutingAccountSchema>;
export type ClaudeSidecarAuthPlan = z.infer<typeof ClaudeSidecarAuthPlanSchema>;
export type ClaudeSidecarPlanType = z.infer<typeof ClaudeSidecarPlanTypeSchema>;
export type OpenRouterSidecarModelSummary = z.infer<typeof OpenRouterSidecarModelSummarySchema>;
export type OpenRouterSidecarStatusResponse = z.infer<typeof OpenRouterSidecarStatusResponseSchema>;
export type OpenRouterSidecarTestResponse = z.infer<typeof OpenRouterSidecarTestResponseSchema>;
export type OpenRouterSidecarModelsResponse = z.infer<typeof OpenRouterSidecarModelsResponseSchema>;
export type OpenAICompatEndpoint = z.infer<typeof OpenAICompatEndpointResponseSchema>;
export type OpenAICompatEndpointUpdate = z.infer<typeof OpenAICompatEndpointUpdateSchema>;
export type OpenAICompatModelSummary = z.infer<typeof OpenAICompatModelSummarySchema>;
export type OpenAICompatStatusResponse = z.infer<typeof OpenAICompatStatusResponseSchema>;
export type OpenAICompatTestResponse = z.infer<typeof OpenAICompatTestResponseSchema>;
export type OpenAICompatModelsResponse = z.infer<typeof OpenAICompatModelsResponseSchema>;
export type OrcaRouterSidecarModelSummary = z.infer<typeof OrcaRouterSidecarModelSummarySchema>;
export type OrcaRouterSidecarStatusResponse = z.infer<typeof OrcaRouterSidecarStatusResponseSchema>;
export type OrcaRouterSidecarTestResponse = z.infer<typeof OrcaRouterSidecarTestResponseSchema>;
export type OrcaRouterSidecarModelsResponse = z.infer<typeof OrcaRouterSidecarModelsResponseSchema>;
export type OmniRouteSidecarModelSummary = z.infer<typeof OmniRouteSidecarModelSummarySchema>;
export type OmniRouteSidecarStatusResponse = z.infer<typeof OmniRouteSidecarStatusResponseSchema>;
export type OmniRouteSidecarTestResponse = z.infer<typeof OmniRouteSidecarTestResponseSchema>;
export type OmniRouteSidecarModelsResponse = z.infer<typeof OmniRouteSidecarModelsResponseSchema>;
export type OllamaSidecarModelSummary = z.infer<typeof OllamaSidecarModelSummarySchema>;
export type OllamaSidecarStatusResponse = z.infer<typeof OllamaSidecarStatusResponseSchema>;
export type OllamaSidecarTestResponse = z.infer<typeof OllamaSidecarTestResponseSchema>;
export type OllamaSidecarModelsResponse = z.infer<typeof OllamaSidecarModelsResponseSchema>;
export type OpenCodeGoSidecarProtocol = z.infer<typeof OpenCodeGoSidecarProtocolSchema>;
export type OpenCodeGoSidecarModelSummary = z.infer<typeof OpenCodeGoSidecarModelSummarySchema>;
export type OpenCodeGoSidecarStatusResponse = z.infer<typeof OpenCodeGoSidecarStatusResponseSchema>;
export type OpenCodeGoSidecarTestResponse = z.infer<typeof OpenCodeGoSidecarTestResponseSchema>;
export type OpenCodeGoSidecarModelsResponse = z.infer<typeof OpenCodeGoSidecarModelsResponseSchema>;
export type SettingProvenance = z.infer<typeof SettingProvenanceSchema>;
export type AdditionalQuotaRoutingPolicy = z.infer<typeof AdditionalQuotaRoutingPolicySchema>;
export type CustomAliasCatalogEntry = z.infer<typeof CustomAliasCatalogEntrySchema>;

export const UpstreamProxyEndpointSchema = z.object({
  id: z.string(),
  name: z.string(),
  scheme: z.enum(["http", "https", "socks5", "socks5h"]),
  host: z.string(),
  port: z.number().int(),
  username: z.string().nullable().optional(),
  isActive: z.boolean(),
  // Credentials cross the LB-to-proxy hop unencrypted (http/socks5 with a
  // username or password); the endpoint list renders a warning.
  plaintextCredentials: z.boolean().optional().default(false),
});

export const UpstreamProxyEndpointCreateRequestSchema = z.object({
  name: z.string().trim().min(1).max(128),
  scheme: z.enum(["http", "https", "socks5", "socks5h"]),
  host: z.string().trim().min(1).max(255),
  port: z.number().int().min(1).max(65535),
  username: z.string().trim().max(255).nullable().optional(),
  password: z.string().max(1024).nullable().optional(),
  isActive: z.boolean().optional().default(true),
});

export const UpstreamProxyEndpointTestResponseSchema = z.object({
  endpointId: z.string(),
  ok: z.boolean(),
  statusCode: z.number().int().nullable().optional(),
  elapsedMs: z.number().int().nullable().optional(),
  error: z.string().nullable().optional(),
});

export const UpstreamProxyPoolSchema = z.object({
  id: z.string(),
  name: z.string(),
  isActive: z.boolean(),
  endpointIds: z.array(z.string()),
});

export const UpstreamProxyPoolCreateRequestSchema = z.object({
  name: z.string().trim().min(1).max(128),
  endpointIds: z.array(z.string()).default([]),
  isActive: z.boolean().optional().default(true),
});

export const UpstreamProxyPoolMemberRequestSchema = z.object({
  endpointId: z.string().min(1),
  sortOrder: z.number().int().optional().default(0),
  weight: z.number().int().min(1).optional().default(1),
  isActive: z.boolean().optional().default(true),
});

export const AccountProxyBindingSchema = z.object({
  accountId: z.string(),
  poolId: z.string(),
  isActive: z.boolean(),
});

export const AccountProxyBindingRequestSchema = z.object({
  poolId: z.string().min(1),
  isActive: z.boolean().optional().default(true),
});

export const UpstreamProxyAdminSchema = z.object({
  routingEnabled: z.boolean(),
  defaultPoolId: z.string().nullable(),
  endpoints: z.array(UpstreamProxyEndpointSchema),
  pools: z.array(UpstreamProxyPoolSchema),
  bindings: z.array(AccountProxyBindingSchema),
});

// M4 model catalogue: per-model context window overrides. `source` is
// "dashboard" when a dashboard row exists for the slug and "env" when only the
// CODEX_LB_MODEL_CONTEXT_WINDOW_OVERRIDES entry applies; `envValue` is that
// entry (null when the environment has none).
export const ModelContextWindowOverrideSchema = z.object({
  slug: z.string().min(1),
  contextWindow: z.number().int().positive(),
  source: z.enum(["dashboard", "env"]),
  envValue: z.number().int().positive().nullable().optional().default(null),
});

export const ModelContextWindowOverridesSchema = z.object({
  overrides: z.array(ModelContextWindowOverrideSchema),
});

export const ModelContextWindowOverrideUpsertRequestSchema = z.object({
  contextWindow: z.number().int().positive(),
});
// end M4 model catalogue

export const TelemetryConsentStateSchema = z.enum(["undecided", "enabled", "disabled"]);
export const TelemetryConsentSourceSchema = z.enum(["env", "persisted", "default"]);

// Wire-format (snake_case) mirror of app/modules/telemetry/schemas.py. Every
// object is strict so backend drift (renamed, added, or removed fields) fails
// schema parsing instead of passing silently. Bucket values come from
// openspec/specs/telemetry/context.md ("Bucket sets").
const TelemetryDeploymentSnapshotSchema = z.strictObject({
  method: z.enum(["docker", "k8s", "pip", "bare"]),
  db_backend: z.enum(["sqlite", "postgres"]),
  db_size_bucket: z.enum(["unknown", "<100MB", "100MB-1GB", "1-5GB", "5-10GB", "10-50GB", "50GB+"]),
  replicas: z.number().int().min(1),
  reverse_proxy: z.boolean(),
});

// Exact local account-row counts (never unique upstream accounts); API key
// count, cost, and database size stay bucketed.
const TelemetryAccountsSnapshotSchema = z.strictObject({
  total: z.number().int().min(0),
  per_plan: z.record(z.string(), z.number().int().min(0)),
  per_status: z.record(z.string(), z.number().int().min(0)),
  workspace_accounts: z.boolean(),
  routing_policy: z.string(),
  limit_warmup_enabled: z.boolean(),
  egress_proxy_used: z.boolean(),
});

const TelemetryRequestKindsSnapshotSchema = z.strictObject({
  responses: z.number().int().min(0),
  chat: z.number().int().min(0),
  images: z.number().int().min(0),
  unknown: z.number().int().min(0),
});

const TelemetryTransportMixSnapshotSchema = z.strictObject({
  ws: z.number(),
  http_bridge: z.number(),
});

const TelemetryServiceTierMixSnapshotSchema = z.strictObject({
  default: z.number(),
  flex: z.number(),
  priority: z.number(),
});

const TelemetryModelUsageSnapshotSchema = z.strictObject({
  name: z.string(),
  share: z.number(),
  reasoning: z.record(z.string(), z.number()),
  avg_output_tokens_bucket: z.enum(["<250", "250-1k", "1k-4k", "4k-16k", "16k+"]),
});

// Rolling seven-day state at transmission time: windows overlap between
// heartbeats, so these values are never summed across snapshots.
const TelemetryUsageSnapshotSchema = z.strictObject({
  requests: z.number().int().min(0),
  success_rate: z.number().min(0).max(1),
  tokens_input: z.number().int().min(0),
  tokens_output: z.number().int().min(0),
  tokens_cached_ratio: z.number().min(0).max(1),
  cost_usd_bucket: z.enum(["<10", "10-100", "100-1k", "1k-10k", "10k-50k", "50k+"]),
  request_kinds: TelemetryRequestKindsSnapshotSchema,
  transport_mix: TelemetryTransportMixSnapshotSchema,
  service_tier_mix: TelemetryServiceTierMixSnapshotSchema,
  clients: z.record(z.string(), z.number()),
  clients_other_ratio: z.number().min(0).max(1),
  models: z.array(TelemetryModelUsageSnapshotSchema),
  latency_ms_p50: z.number().int().min(0),
  ttft_ms_p50: z.number().int().min(0),
  ttft_ms_p95: z.number().int().min(0),
  rate_limit_429_ratio: z.number().min(0).max(1),
  top_upstream_errors: z.array(z.string()).max(5),
});

const TelemetryFeaturesSnapshotSchema = z.strictObject({
  api_firewall: z.boolean(),
  quota_planner: z.boolean(),
  sticky_sessions: z.boolean(),
  conversation_archive: z.boolean(),
  automations: z.boolean(),
  fleet: z.boolean(),
  model_sources_count: z.number().int().min(0),
  api_keys_bucket: z.enum(["0", "1", "2-5", "6-20", "21-100", "100+"]),
  prometheus: z.boolean(),
  otel: z.boolean(),
  dashboard_auth: z.boolean(),
  reset_credits: z.boolean(),
  image_api_used: z.boolean(),
});

export const TelemetrySnapshotSchema = z.strictObject({
  schema_version: z.literal(2),
  consent: z.enum(["undecided", "enabled"]),
  instance_id: z.string(),
  version: z.string(),
  python: z.string(),
  os: z.string(),
  arch: z.string(),
  uptime_hours: z.number().int().min(0),
  deploy: TelemetryDeploymentSnapshotSchema,
  accounts: TelemetryAccountsSnapshotSchema,
  usage_7d: TelemetryUsageSnapshotSchema,
  features: TelemetryFeaturesSnapshotSchema,
});

// The heartbeat body: the exact envelope the instance transmits at startup
// and once per day. The consent dialog and the settings preview render it
// verbatim.
export const TelemetrySnapshotEnvelopeSchema = z.strictObject({
  instance_id: z.string(),
  metrics: TelemetrySnapshotSchema,
  timestamp: z.iso.datetime({ offset: true }),
});

// Sparse fixed-edge histogram: bucket index -> count, zero buckets omitted.
function telemetryHistogramSchema(bucketCount: number) {
  const bucketIndexes = new Set(Array.from({ length: bucketCount }, (_, index) => String(index)));
  return z.strictObject({
    sample_count: z.number().int().min(0),
    buckets: z.record(z.string().refine((key) => bucketIndexes.has(key)), z.number().int().min(0)),
  }).refine(
    (histogram) => histogram.sample_count === Object.values(histogram.buckets).reduce((sum, count) => sum + count, 0),
    { message: "Histogram sample_count must equal the bucket sum", path: ["sample_count"] },
  );
}

const TelemetryLatencyHistogramSchema = telemetryHistogramSchema(14);
const TelemetryTpsHistogramSchema = telemetryHistogramSchema(11);

const TelemetryDimensionEntrySchema = z.strictObject({
  name: z.string(),
  requests: z.number().int().min(0),
  latency_ms: TelemetryLatencyHistogramSchema,
  ttft_ms: TelemetryLatencyHistogramSchema,
  tps: TelemetryTpsHistogramSchema,
});

// Independent marginals of one day; no entry is keyed by two dimensions.
const TelemetryDayDimensionsSchema = z.strictObject({
  models: z.array(TelemetryDimensionEntrySchema),
  clients: z.array(TelemetryDimensionEntrySchema),
  transport: z.array(TelemetryDimensionEntrySchema),
  upstream_transport: z.array(TelemetryDimensionEntrySchema),
  service_tier: z.array(TelemetryDimensionEntrySchema),
  request_kinds: TelemetryRequestKindsSnapshotSchema,
  global: TelemetryDimensionEntrySchema,
});

const TelemetryOutcomesSchema = z.strictObject({
  success: z.number().int().min(0),
  error: z.number().int().min(0),
  cancelled: z.number().int().min(0),
});

const TelemetryDayErrorsSchema = z.strictObject({
  upstream_error_class: z.record(z.string(), z.number().int().min(0)),
  failure_phase: z.record(z.string(), z.number().int().min(0)),
  http_status_class: z.record(z.string(), z.number().int().min(0)),
  outcomes: TelemetryOutcomesSchema,
});

// The completed-UTC-day body, keyed by (instance_id, utc_date, schema_version)
// so redelivery replaces rather than adds.
export const TelemetryDaySchema = z.strictObject({
  schema_version: z.literal(2),
  instance_id: z.string(),
  utc_date: z.iso.date(),
  dimensions: TelemetryDayDimensionsSchema,
  errors: TelemetryDayErrorsSchema,
});

// Both bodies the instance would transmit right now, built by the same
// constructors the sender uses.
export const TelemetryPreviewSchema = z.strictObject({
  heartbeat: TelemetrySnapshotEnvelopeSchema,
  day: TelemetryDaySchema,
});

export const TelemetryConsentSchema = z.object({
  state: TelemetryConsentStateSchema,
  source: TelemetryConsentSourceSchema,
  active: z.boolean(),
  // Current consent notice version; the backend attaches a preview until
  // this installation has acknowledged it.
  notice_version: z.number().int(),
  // Present only when the backend built the bodies: undecided consent with
  // default source, an unacknowledged notice version (both dialog cases), or
  // an explicit include_preview request.
  preview: TelemetryPreviewSchema.nullable(),
});

export const TelemetryConsentUpdateRequestSchema = z.object({
  enabled: z.boolean(),
});

export type UpstreamProxyEndpoint = z.infer<typeof UpstreamProxyEndpointSchema>;
export type UpstreamProxyEndpointCreateRequest = z.infer<typeof UpstreamProxyEndpointCreateRequestSchema>;
export type UpstreamProxyEndpointTestResponse = z.infer<typeof UpstreamProxyEndpointTestResponseSchema>;
export type UpstreamProxyPool = z.infer<typeof UpstreamProxyPoolSchema>;
export type UpstreamProxyPoolCreateRequest = z.infer<typeof UpstreamProxyPoolCreateRequestSchema>;
export type UpstreamProxyPoolMemberRequest = z.infer<typeof UpstreamProxyPoolMemberRequestSchema>;
export type AccountProxyBinding = z.infer<typeof AccountProxyBindingSchema>;
export type AccountProxyBindingRequest = z.infer<typeof AccountProxyBindingRequestSchema>;
export type UpstreamProxyAdmin = z.infer<typeof UpstreamProxyAdminSchema>;
export type ModelContextWindowOverride = z.infer<typeof ModelContextWindowOverrideSchema>;
export type ModelContextWindowOverrides = z.infer<typeof ModelContextWindowOverridesSchema>;
export type ModelContextWindowOverrideUpsertRequest = z.infer<typeof ModelContextWindowOverrideUpsertRequestSchema>;
export type TelemetrySnapshot = z.infer<typeof TelemetrySnapshotSchema>;
export type TelemetrySnapshotEnvelope = z.infer<typeof TelemetrySnapshotEnvelopeSchema>;
export type TelemetryDay = z.infer<typeof TelemetryDaySchema>;
export type TelemetryPreview = z.infer<typeof TelemetryPreviewSchema>;
export type TelemetryConsent = z.infer<typeof TelemetryConsentSchema>;
export type TelemetryConsentUpdateRequest = z.infer<typeof TelemetryConsentUpdateRequestSchema>;
