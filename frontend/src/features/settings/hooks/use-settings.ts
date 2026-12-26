import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";

import {
  CLAUDE_PAUSE_MUTATION_KEY,
  optimisticallySetAccountPause,
  usePendingClaudePauses,
} from "@/features/accounts/pause-cache";
import { ApiError } from "@/lib/api-client";
import type { AccountSummary, SidecarAuthAccount } from "@/features/accounts/schemas";
import type { DashboardOverview } from "@/features/dashboard/schemas";
import {
  addUpstreamProxyPoolMember,
  acknowledgeTelemetryNotice,
  createUpstreamProxyEndpoint,
  createUpstreamProxyPool,
  getClaudeSidecarQuota,
  getClaudeSidecarRouting,
  getClaudeSidecarStatus,
  addCliproxyCatalogModel,
  createCliproxyApiKey,
  deleteCliproxyApiKey,
  deleteCliproxyCredential,
  getCliproxyAccounts,
  getCliproxyCredentialRefresh,
  startCliproxyCredentialRefresh,
  updateCliproxyApiKey,
  updateCliproxyCredentialFields,
  updateCliproxyCredentialStatus,
  uploadCliproxyCredential,
  getOllamaSidecarStatus,
  getOmniRouteSidecarStatus,
  getOpenCodeGoSidecarStatus,
  getOpenRouterSidecarStatus,
  getOpenAICompatStatus,
  getOrcaRouterSidecarStatus,
  deleteModelContextWindowOverride,
  getModelContextWindowOverrides,
  getSettings,
  listClaudeSidecarModels,
  listOllamaSidecarModels,
  listOmniRouteSidecarModels,
  listOpenCodeGoSidecarModels,
  listOpenRouterSidecarModels,
  listOpenAICompatModels,
  listOrcaRouterSidecarModels,
  getTelemetryConsent,
  getUpstreamProxyAdmin,
  putAccountProxyBinding,
  setClaudeSidecarAccountExcludedModels,
  setClaudeSidecarAccountPaused,
  setClaudeSidecarAccountPriority,
  setClaudeSidecarRoutingStrategy,
  setClaudeSidecarSessionAffinity,
  testClaudeSidecarConnection,
  testOllamaSidecarConnection,
  testOmniRouteSidecarConnection,
  testOpenCodeGoSidecarConnection,
  testOpenRouterSidecarConnection,
  testOpenAICompatConnection,
  testOrcaRouterSidecarConnection,
  putModelContextWindowOverride,
  testUpstreamProxyEndpoint,
  updateSettings,
  updateTelemetryConsent,
} from "@/features/settings/api";
import type {
  AccountProxyBindingRequest,
  ClaudeSidecarRoutingStrategy,
  ClaudeSidecarRoutingResponse,
  ClaudeSidecarRoutingAccount,
  ClaudeSidecarQuotaResponse,
  DashboardSettings,
  SettingsUpdateRequest,
  TelemetryConsentUpdateRequest,
  UpstreamProxyEndpointCreateRequest,
  UpstreamProxyPoolCreateRequest,
  UpstreamProxyPoolMemberRequest,
} from "@/features/settings/schemas";

const SETTINGS_DETAIL_QUERY_KEY = ["settings", "detail"] as const;
const SETTINGS_UPSTREAM_PROXY_QUERY_KEY = ["settings", "upstream-proxy"] as const;
const CLAUDE_SIDECAR_ROUTING_QUERY_KEY = ["settings", "claude-sidecar", "routing"] as const;
export const CLIPROXY_ACCOUNTS_QUERY_KEY = ["settings", "cliproxy-accounts"] as const;

let settingsSaveChain: Promise<unknown> = Promise.resolve();

function enqueueSettingsSave<T>(work: () => Promise<T>): Promise<T> {
  const run = settingsSaveChain.then(work, work);
  settingsSaveChain = run.then(
    () => undefined,
    () => undefined,
  );
  return run;
}

function isSettingsConflict(error: unknown): error is ApiError {
  return error instanceof ApiError && error.code === "settings_conflict";
}

const SETTINGS_COLLECTION_FIELDS = [
  "additionalQuotaRoutingPolicies",
  "modelAliases",
  "customAliasCatalog",
  "claudeSidecarModelPrefixes",
  "claudeSidecarFullModels",
  "claudeSidecarAuthPlans",
  "openrouterSidecarModelPrefixes",
  "openrouterSidecarFullModels",
  "openaiCompatEndpoints",
  "orcarouterSidecarModelPrefixes",
  "orcarouterSidecarFullModels",
  "omnirouteSidecarModelPrefixes",
  "omnirouteSidecarFullModels",
  "omnirouteSidecarSelectedModels",
  "ollamaSidecarModelPrefixes",
  "ollamaSidecarFullModels",
  "opencodeGoSidecarModelPrefixes",
  "opencodeGoSidecarFullModels",
  "weeklyPaceWorkingDays",
] as const satisfies ReadonlyArray<keyof SettingsUpdateRequest>;

type LastSettingsWrite = {
  version: number;
  collectionFields: Set<(typeof SETTINGS_COLLECTION_FIELDS)[number]>;
};

const lastWriteByClient = new WeakMap<QueryClient, LastSettingsWrite>();

function patchContainsCollection(fields: Partial<SettingsUpdateRequest>): boolean {
  return SETTINGS_COLLECTION_FIELDS.some((field) => fields[field] !== undefined);
}

function rememberWrittenVersion(
  queryClient: QueryClient,
  saved: DashboardSettings,
  fields: Partial<SettingsUpdateRequest>,
): DashboardSettings {
  if (saved.version !== undefined) {
    lastWriteByClient.set(queryClient, {
      version: saved.version,
      collectionFields: new Set(SETTINGS_COLLECTION_FIELDS.filter((field) => fields[field] !== undefined)),
    });
  }
  return saved;
}

async function persistSettingsPatch(
  queryClient: ReturnType<typeof useQueryClient>,
  patch: Partial<SettingsUpdateRequest>,
): Promise<DashboardSettings> {
  const snapshotVersion = patch.expectedVersion;
  const fields = { ...patch };
  delete fields.expectedVersion;
  const send = (expectedVersion: number | undefined) =>
    updateSettings(
      expectedVersion === undefined ? fields : { ...fields, expectedVersion },
    );
  let cached = queryClient.getQueryData<DashboardSettings>(SETTINGS_DETAIL_QUERY_KEY);
  if (cached === undefined) {
    cached = await getSettings();
    queryClient.setQueryData(SETTINGS_DETAIL_QUERY_KEY, cached);
  }
  const lastWrite = lastWriteByClient.get(queryClient);
  const overlapsOwnWrite =
    lastWrite !== undefined &&
    SETTINGS_COLLECTION_FIELDS.some(
      (field) => fields[field] !== undefined && lastWrite.collectionFields.has(field),
    );
  if (
    patchContainsCollection(fields) &&
    snapshotVersion !== undefined &&
    cached.version !== undefined &&
    snapshotVersion !== cached.version &&
    (cached.version !== lastWrite?.version || overlapsOwnWrite)
  ) {
    throw new ApiError({
      message: "Settings were modified since this form was loaded; reload and retry",
      status: 409,
      code: "settings_conflict",
    });
  }
  try {
    return rememberWrittenVersion(queryClient, await send(cached.version), fields);
  } catch (error) {
    if (!isSettingsConflict(error)) {
      throw error;
    }
    const fresh = await getSettings();
    queryClient.setQueryData(SETTINGS_DETAIL_QUERY_KEY, fresh);
    if (patchContainsCollection(fields)) {
      throw error;
    }
    return rememberWrittenVersion(queryClient, await send(fresh.version), fields);
  }
}

export function useSettings() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();

  const { data, error, isFetching, isLoading, isPending, isSuccess, refetch } = useQuery({
    queryKey: SETTINGS_DETAIL_QUERY_KEY,
    queryFn: getSettings,
  });
  const settingsQuery = { data, error, isFetching, isLoading, isPending, isSuccess, refetch };

  const updateSettingsMutation = useMutation({
    mutationFn: (patch: Partial<SettingsUpdateRequest>) =>
      enqueueSettingsSave(async () => {
        const saved = await persistSettingsPatch(queryClient, patch);
        await queryClient.invalidateQueries({ queryKey: SETTINGS_DETAIL_QUERY_KEY });
        await queryClient.invalidateQueries({ queryKey: SETTINGS_UPSTREAM_PROXY_QUERY_KEY });
        await queryClient.invalidateQueries({ queryKey: CLIPROXY_ACCOUNTS_QUERY_KEY });
        return saved;
      }),
    onSuccess: () => {
      toast.success(t("settings.toasts.saved"));
    },
    onError: (error: Error) => {
      toast.error(error.message || t("settings.toasts.saveFailed"));
      if (isSettingsConflict(error)) {
        void queryClient.invalidateQueries({ queryKey: SETTINGS_DETAIL_QUERY_KEY });
      }
    },
  });

  return {
    settingsQuery,
    updateSettingsMutation,
  };
}

export function useTelemetryConsent(options?: { enabled?: boolean }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();

  const { data, error, isFetching, isLoading, isPending, isSuccess, refetch } = useQuery({
    queryKey: ["settings", "telemetry"],
    queryFn: () => getTelemetryConsent(),
    enabled: options?.enabled ?? true,
  });
  const telemetryConsentQuery = { data, error, isFetching, isLoading, isPending, isSuccess, refetch };

  const updateTelemetryConsentMutation = useMutation({
    mutationFn: (payload: TelemetryConsentUpdateRequest) => updateTelemetryConsent(payload),
    onSuccess: () => {
      toast.success(t("settings.telemetry.toasts.saved"));
      void queryClient.invalidateQueries({ queryKey: ["settings", "telemetry"] });
    },
    onError: (error: Error) => {
      toast.error(error.message || t("settings.telemetry.toasts.saveFailed"));
    },
  });

  const acknowledgeTelemetryNoticeMutation = useMutation({
    mutationFn: (noticeVersion: number) => acknowledgeTelemetryNotice(noticeVersion),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["settings", "telemetry"] });
    },
    onError: (error: Error) => {
      toast.error(error.message || t("settings.telemetry.toasts.saveFailed"));
    },
  });

  return {
    telemetryConsentQuery,
    updateTelemetryConsentMutation,
    acknowledgeTelemetryNoticeMutation,
  };
}

// On-demand snapshot preview for the settings "View collected data" dialog.
// The snapshot build is expensive, so the query stays idle until `enabled`
// flips true (the dialog opens); consent mutations invalidate it via the
// ["settings", "telemetry"] key prefix.
export function useTelemetryPreview(enabled: boolean) {
  const { data, error, isFetching, isLoading, isPending, isSuccess, refetch } = useQuery({
    queryKey: ["settings", "telemetry", "preview"],
    queryFn: () => getTelemetryConsent({ includePreview: true }),
    enabled,
  });
  return {
    telemetryPreviewQuery: { data, error, isFetching, isLoading, isPending, isSuccess, refetch },
  };
}

// `enabled: false` keeps the admin query idle for principals the backend would
// answer with 403 (read-only guests).
export function useUpstreamProxyAdmin(options?: { enabled?: boolean }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();

  const {
    data: upstreamProxyData,
    error: upstreamProxyError,
    isFetching: upstreamProxyIsFetching,
    isLoading: upstreamProxyIsLoading,
    isPending: upstreamProxyIsPending,
    isSuccess: upstreamProxyIsSuccess,
    refetch: refetchUpstreamProxy,
  } = useQuery({
    queryKey: ["settings", "upstream-proxy"],
    queryFn: getUpstreamProxyAdmin,
    enabled: options?.enabled ?? true,
  });
  const upstreamProxyQuery = {
    data: upstreamProxyData,
    error: upstreamProxyError,
    isFetching: upstreamProxyIsFetching,
    isLoading: upstreamProxyIsLoading,
    isPending: upstreamProxyIsPending,
    isSuccess: upstreamProxyIsSuccess,
    refetch: refetchUpstreamProxy,
  };

  const createEndpointMutation = useMutation({
    mutationFn: (payload: UpstreamProxyEndpointCreateRequest) => createUpstreamProxyEndpoint(payload),
    onSuccess: () => {
      toast.success(t("upstreamProxy.toasts.endpointCreated"));
      void queryClient.invalidateQueries({ queryKey: ["settings", "upstream-proxy"] });
      void queryClient.invalidateQueries({ queryKey: ["settings", "detail"] });
    },
    onError: (error: Error) => {
      toast.error(error.message || t("upstreamProxy.toasts.endpointCreateFailed"));
    },
  });

  const createPoolMutation = useMutation({
    mutationFn: (payload: UpstreamProxyPoolCreateRequest) => createUpstreamProxyPool(payload),
    onSuccess: () => {
      toast.success(t("upstreamProxy.toasts.poolCreated"));
      void queryClient.invalidateQueries({ queryKey: ["settings", "upstream-proxy"] });
      void queryClient.invalidateQueries({ queryKey: ["settings", "detail"] });
    },
    onError: (error: Error) => {
      toast.error(error.message || t("upstreamProxy.toasts.poolCreateFailed"));
    },
  });

  const addPoolMemberMutation = useMutation({
    mutationFn: ({ poolId, payload }: { poolId: string; payload: UpstreamProxyPoolMemberRequest }) =>
      addUpstreamProxyPoolMember(poolId, payload),
    onSuccess: () => {
      toast.success(t("upstreamProxy.toasts.memberAdded"));
      void queryClient.invalidateQueries({ queryKey: ["settings", "upstream-proxy"] });
      void queryClient.invalidateQueries({ queryKey: ["settings", "detail"] });
    },
    onError: (error: Error) => {
      toast.error(error.message || t("upstreamProxy.toasts.poolUpdateFailed"));
    },
  });

  const testEndpointMutation = useMutation({
    mutationFn: (endpointId: string) => testUpstreamProxyEndpoint(endpointId),
    onSuccess: (result) => {
      if (result.ok) {
        toast.success(t("upstreamProxy.toasts.endpointReachable"));
      } else {
        toast.error(result.error || t("upstreamProxy.toasts.endpointTestFailed"));
      }
    },
    onError: (error: Error) => {
      toast.error(error.message || t("upstreamProxy.toasts.endpointTestFailed"));
    },
  });

  const accountBindingMutation = useMutation({
    mutationFn: ({ accountId, payload }: { accountId: string; payload: AccountProxyBindingRequest }) =>
      putAccountProxyBinding(accountId, payload),
    onSuccess: () => {
      toast.success(t("upstreamProxy.toasts.accountBindingSaved"));
      void queryClient.invalidateQueries({ queryKey: ["settings", "upstream-proxy"] });
      void queryClient.invalidateQueries({ queryKey: ["settings", "detail"] });
    },
    onError: (error: Error) => {
      toast.error(error.message || t("upstreamProxy.toasts.accountBindingFailed"));
    },
  });

  return {
    upstreamProxyQuery,
    createEndpointMutation,
    createPoolMutation,
    addPoolMemberMutation,
    testEndpointMutation,
    accountBindingMutation,
  };
}

export type SidecarConnectionProvider =
  | "claude"
  | "openrouter"
  | "orcarouter"
  | "omniroute"
  | "ollama"
  | "opencodeGo";

const SIDECAR_TEST_CONFIG: Record<
  SidecarConnectionProvider,
  {
    queryKey: string;
    testConnection: () => Promise<unknown>;
    successMessage: string;
    errorMessage: string;
  }
> = {
  claude: {
    queryKey: "claude-sidecar",
    testConnection: testClaudeSidecarConnection,
    successMessage: "Claude sidecar tested",
    errorMessage: "Claude sidecar test failed",
  },
  openrouter: {
    queryKey: "openrouter-sidecar",
    testConnection: testOpenRouterSidecarConnection,
    successMessage: "OpenRouter sidecar tested",
    errorMessage: "OpenRouter sidecar test failed",
  },
  orcarouter: {
    queryKey: "orcarouter-sidecar",
    testConnection: testOrcaRouterSidecarConnection,
    successMessage: "OrcaRouter tested",
    errorMessage: "OrcaRouter test failed",
  },
  omniroute: {
    queryKey: "omniroute-sidecar",
    testConnection: testOmniRouteSidecarConnection,
    successMessage: "OmniRoute sidecar tested",
    errorMessage: "OmniRoute sidecar test failed",
  },
  ollama: {
    queryKey: "ollama-sidecar",
    testConnection: testOllamaSidecarConnection,
    successMessage: "Ollama sidecar tested",
    errorMessage: "Ollama sidecar test failed",
  },
  opencodeGo: {
    queryKey: "opencode-go-sidecar",
    testConnection: testOpenCodeGoSidecarConnection,
    successMessage: "OpenCode Go tested",
    errorMessage: "OpenCode Go test failed",
  },
};

/**
 * Shared connection-test mutation for sidecar integrations.
 *
 * Status, settings detail, accounts, and models queries are invalidated in
 * `onSettled` (not `onSuccess`) so a failed test still refreshes the Accounts
 * tab connection status with the latest recorded health.
 */
export function useSidecarConnectionTest(provider: SidecarConnectionProvider) {
  const queryClient = useQueryClient();
  const config = SIDECAR_TEST_CONFIG[provider];
  return useMutation({
    mutationFn: config.testConnection,
    onSuccess: () => {
      toast.success(config.successMessage);
    },
    onError: (error: Error) => {
      toast.error(error.message || config.errorMessage);
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["settings", config.queryKey] });
      void queryClient.invalidateQueries({ queryKey: ["settings", "detail"] });
      void queryClient.invalidateQueries({ queryKey: ["accounts"] });
      void queryClient.invalidateQueries({ queryKey: ["models"] });
    },
  });
}

export function useClaudeSidecarAccountPause() {
  const queryClient = useQueryClient();
  const pending = usePendingClaudePauses();
  const mutation = useMutation({
    mutationKey: CLAUDE_PAUSE_MUTATION_KEY,
    mutationFn: async ({ name, paused }: { name: string; paused: boolean }) => {
      const response = await setClaudeSidecarAccountPaused(name, paused);
      if (response.status !== "healthy") {
        throw new Error(response.message || "Failed to update CLIProxyAPI account pause state");
      }
      return response;
    },
    onMutate: ({ name, paused }) => optimisticallySetAccountPause(queryClient, { kind: "claude", name, paused }),
    onError: (error: Error) => {
      toast.error(error.message || "Failed to update CLIProxyAPI account pause state");
    },
    onSettled: async (data, error, { name, paused }, patch) => {
      await patch?.finish(error !== null);
      if (data) {
        await queryClient.cancelQueries({ queryKey: CLAUDE_SIDECAR_ROUTING_QUERY_KEY });
        // Keep the saved action visible when the pending Settings override clears.
        queryClient.setQueryData<ClaudeSidecarRoutingResponse>(CLAUDE_SIDECAR_ROUTING_QUERY_KEY, (routing) =>
          routing && {
            ...routing,
            accounts: routing.accounts.map((account) => account.name === name ? { ...account, paused } : account),
          },
        );
      }
      void queryClient.invalidateQueries({ queryKey: CLAUDE_SIDECAR_ROUTING_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: ["settings", "claude-sidecar", "quota"] });
      void queryClient.invalidateQueries({ queryKey: ["accounts", "list"] });
      void queryClient.invalidateQueries({ queryKey: ["dashboard"] });
      void queryClient.invalidateQueries({ queryKey: CLIPROXY_ACCOUNTS_QUERY_KEY });
    },
  });
  return { ...mutation, pendingPausedFor: (name: string) => pending.find((request) => request.name === name)?.paused };
}

export function useClaudeSidecarAccountExcludedModels() {
  const queryClient = useQueryClient();
  const reconcileCaches = async (name: string, saved?: ClaudeSidecarRoutingAccount | null) => {

      await Promise.all([
        queryClient.cancelQueries({ queryKey: ["settings", "claude-sidecar", "routing"] }),
        queryClient.cancelQueries({ queryKey: ["settings", "claude-sidecar", "quota"] }),
        queryClient.cancelQueries({ queryKey: ["accounts", "list"] }),
        queryClient.cancelQueries({ queryKey: ["dashboard", "overview"] }),
      ]);
      const reconcile = <T extends Pick<SidecarAuthAccount, "name" | "excludedModels" | "excludedModelsState">>(account: T): T =>
        account.name === name
          ? { ...account, excludedModels: saved?.excludedModels ?? account.excludedModels, excludedModelsState: saved?.excludedModelsState ?? "unreadable" }
          : account;
      const reconcileSummary = (account: AccountSummary): AccountSummary => ({
        ...account,
        sidecarAuths: account.sidecarAuths.map(reconcile),
      });
      queryClient.setQueriesData<ClaudeSidecarRoutingResponse>(
        { queryKey: ["settings", "claude-sidecar", "routing"] },
        (data) => data && { ...data, accounts: data.accounts.map(reconcile) },
      );
      queryClient.setQueriesData<ClaudeSidecarQuotaResponse>(
        { queryKey: ["settings", "claude-sidecar", "quota"] },
        (data) => data && { ...data, accounts: data.accounts.map(reconcile) },
      );
      queryClient.setQueriesData<{ accounts: AccountSummary[] }>(
        { queryKey: ["accounts", "list"] },
        (data) => data && { ...data, accounts: data.accounts.map(reconcileSummary) },
      );
      queryClient.setQueriesData<DashboardOverview>(
        { queryKey: ["dashboard", "overview"] },
        (data) => data && { ...data, accounts: data.accounts.map(reconcileSummary) },
      );
  };
  return useMutation({
    mutationFn: ({ name, excludedModels }: { name: string; excludedModels: string[] }) =>
      setClaudeSidecarAccountExcludedModels(name, excludedModels),
    onSuccess: async (response, { name }) => {
      if (response.status !== "healthy") {
        toast.error(response.message || "Failed to update CLIProxyAPI excluded models");
      }
      const saved = response.savedAccount?.name === name ? response.savedAccount
        : response.status === "healthy" ? response.accounts.find((account) => account.name === name) : undefined;
      await reconcileCaches(name, saved);
    },
    onError: async (error: Error, { name }) => {
      toast.error(error.message || "Failed to update CLIProxyAPI excluded models");
      await reconcileCaches(name);
    },
    onSettled: () => Promise.all([
      queryClient.invalidateQueries({ queryKey: ["settings", "claude-sidecar", "routing"] }),
      queryClient.invalidateQueries({ queryKey: ["settings", "claude-sidecar", "quota"] }),
      queryClient.invalidateQueries({ queryKey: ["accounts", "list"] }),
      queryClient.invalidateQueries({ queryKey: ["dashboard"] }),
    ]),
  });
}

function useSessionAffinityMutation() {
  const queryClient = useQueryClient();
  const routingQueryKey = ["settings", "claude-sidecar", "routing"] as const;
  return useMutation({
    mutationFn: (sessionAffinity: boolean) => setClaudeSidecarSessionAffinity(sessionAffinity),
    onSuccess: (data) => {
      if (data.status !== "healthy") {
        toast.error(data.message || "Failed to update CLIProxyAPI session affinity");
        return;
      }
      queryClient.setQueryData(routingQueryKey, data);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Failed to update CLIProxyAPI session affinity");
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: routingQueryKey });
    },
  });
}

export function useClaudeSidecarSessionAffinity(enabled: boolean) {
  const routingQuery = useQuery({
    queryKey: ["settings", "claude-sidecar", "routing"],
    queryFn: getClaudeSidecarRouting,
    enabled,
  });
  const sessionAffinityMutation = useSessionAffinityMutation();
  return { routingQuery, sessionAffinityMutation };
}

export function useClaudeSidecar(options?: { routingEnabled?: boolean }) {
  const queryClient = useQueryClient();
  const routingQueryKey = ["settings", "claude-sidecar", "routing"] as const;
  const statusQuery = useQuery({
    queryKey: ["settings", "claude-sidecar", "status"],
    queryFn: getClaudeSidecarStatus,
  });
  const modelsQuery = useQuery({
    queryKey: ["settings", "claude-sidecar", "models"],
    queryFn: listClaudeSidecarModels,
  });
  const routingQuery = useQuery({
    queryKey: routingQueryKey,
    queryFn: getClaudeSidecarRouting,
    enabled: options?.routingEnabled ?? false,
  });
  const strategyMutation = useMutation({
    mutationFn: (strategy: ClaudeSidecarRoutingStrategy) => setClaudeSidecarRoutingStrategy(strategy),
    onError: (error: Error) => {
      toast.error(error.message || "Failed to update CLIProxyAPI routing strategy");
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: routingQueryKey });
    },
  });
  const priorityMutation = useMutation({
    mutationFn: ({ name, priority }: { name: string; priority: number }) =>
      setClaudeSidecarAccountPriority(name, priority),
    onError: (error: Error) => {
      toast.error(error.message || "Failed to update CLIProxyAPI account priority");
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: routingQueryKey });
    },
  });
  const pausedMutation = useClaudeSidecarAccountPause();
  const excludedModelsMutation = useClaudeSidecarAccountExcludedModels();
  const sessionAffinityMutation = useSessionAffinityMutation();
  const testMutation = useSidecarConnectionTest("claude");
  return {
    statusQuery,
    modelsQuery,
    routingQuery,
    strategyMutation,
    priorityMutation,
    pausedMutation,
    excludedModelsMutation,
    sessionAffinityMutation,
    testMutation,
  };
}

export function useCliproxyCredentials(enabled: boolean) {
  const queryClient = useQueryClient();
  const credentialsQuery = useQuery({
    queryKey: CLIPROXY_ACCOUNTS_QUERY_KEY,
    queryFn: () => getCliproxyAccounts(),
    enabled,
    refetchInterval: 60_000,
  });
  const fieldsMutation = useMutation({
    mutationFn: ({ name, body }: { name: string; body: unknown }) => updateCliproxyCredentialFields(name, body),
    onError: (error: Error) => {
      toast.error(error.message || "Failed to update the credential");
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: CLIPROXY_ACCOUNTS_QUERY_KEY });
    },
  });
  const statusMutation = useMutation({
    mutationFn: ({ name, disabled, confirm }: { name: string; disabled: boolean; confirm: boolean }) =>
      updateCliproxyCredentialStatus(name, { disabled, confirm }),
    onError: (error: Error) => {
      toast.error(error.message || "Failed to update the credential");
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: CLIPROXY_ACCOUNTS_QUERY_KEY });
    },
  });
  const [refreshName, setRefreshName] = useState<string | null>(null);
  const refreshQuery = useQuery({
    queryKey: ["settings", "cliproxy-refresh", refreshName],
    queryFn: () => getCliproxyCredentialRefresh(refreshName ?? ""),
    enabled: refreshName !== null,
    refetchInterval: (query) => (query.state.data?.status === "pending" ? 2_000 : false),
  });
  const refreshStatus = refreshQuery.data?.status;
  useEffect(() => {
    if (refreshStatus === "ok" || refreshStatus === "error") {
      void queryClient.invalidateQueries({ queryKey: CLIPROXY_ACCOUNTS_QUERY_KEY });
    }
  }, [queryClient, refreshStatus]);
  const refreshMutation = useMutation({
    mutationFn: (name: string) => startCliproxyCredentialRefresh(name),
    onSuccess: (data, name) => {
      setRefreshName(name);
      queryClient.setQueryData(["settings", "cliproxy-refresh", name], data);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Failed to refresh the credential");
    },
  });
  const deleteMutation = useMutation({
    mutationFn: (name: string) => deleteCliproxyCredential(name),
    onError: (error: Error) => {
      toast.error(error.message || "Failed to delete the credential");
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: CLIPROXY_ACCOUNTS_QUERY_KEY });
    },
  });
  const uploadMutation = useMutation({
    mutationFn: (body: { name: string; document: string }) => uploadCliproxyCredential(body),
    onError: (error: Error) => {
      toast.error(error.message || "Failed to upload the credential");
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: CLIPROXY_ACCOUNTS_QUERY_KEY });
    },
  });
  const apiKeyMutation = useMutation({
    mutationFn: async (
      input:
        | { action: "create"; body: unknown }
        | { action: "update"; kind: string; index: number; body: unknown }
        | { action: "delete"; kind: string; index: number; accountId: string },
    ) => {
      if (input.action === "create") {
        await createCliproxyApiKey(input.body);
        return;
      }
      if (input.action === "update") {
        await updateCliproxyApiKey(input.kind, input.index, input.body);
        return;
      }
      await deleteCliproxyApiKey(input.kind, input.index, input.accountId);
    },
    onError: (error: Error) => {
      toast.error(error.message || "Failed to update the API-key account");
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: CLIPROXY_ACCOUNTS_QUERY_KEY });
    },
  });
  const catalogMutation = useMutation({
    mutationFn: (model: string) => addCliproxyCatalogModel(model),
    onError: (error: Error) => {
      toast.error(error.message || "Failed to add the model");
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: SETTINGS_DETAIL_QUERY_KEY });
    },
  });
  return {
    credentialsQuery,
    fieldsMutation,
    statusMutation,
    refreshMutation,
    refreshQuery,
    deleteMutation,
    uploadMutation,
    apiKeyMutation,
    catalogMutation,
  };
}

export function useClaudeSidecarQuota() {
  const quotaQuery = useQuery({
    queryKey: ["settings", "claude-sidecar", "quota"],
    queryFn: getClaudeSidecarQuota,
    refetchInterval: 180_000,
  });
  return { quotaQuery };
}

export function useOpenRouterSidecar(options?: { modelsEnabled?: boolean }) {
  const statusQuery = useQuery({
    queryKey: ["settings", "openrouter-sidecar", "status"],
    queryFn: getOpenRouterSidecarStatus,
  });
  const modelsQuery = useQuery({
    queryKey: ["settings", "openrouter-sidecar", "models"],
    queryFn: listOpenRouterSidecarModels,
    enabled: options?.modelsEnabled ?? true,
  });
  const testMutation = useSidecarConnectionTest("openrouter");
  return { statusQuery, modelsQuery, testMutation };
}

export function useOpenAICompatSidecar(
  endpointId: string,
  options?: { modelsEnabled?: boolean },
) {
  const queryClient = useQueryClient();
  const enabled = Boolean(endpointId);
  const statusQuery = useQuery({
    queryKey: ["settings", "openai-compat", endpointId, "status"],
    queryFn: () => getOpenAICompatStatus(endpointId),
    enabled,
  });
  const modelsQuery = useQuery({
    queryKey: ["settings", "openai-compat", endpointId, "models"],
    queryFn: () => listOpenAICompatModels(endpointId),
    enabled: enabled && (options?.modelsEnabled ?? true),
  });
  const testMutation = useMutation({
    mutationFn: () => testOpenAICompatConnection(endpointId),
    onSuccess: () => {
      toast.success("OpenAI-compat endpoint tested");
    },
    onError: (error: Error) => {
      toast.error(error.message || "OpenAI-compat endpoint test failed");
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["settings", "openai-compat", endpointId] });
      void queryClient.invalidateQueries({ queryKey: ["settings", "detail"] });
      void queryClient.invalidateQueries({ queryKey: ["accounts"] });
      void queryClient.invalidateQueries({ queryKey: ["models"] });
    },
  });
  return { statusQuery, modelsQuery, testMutation };
}

export function useOrcaRouterSidecar(options?: { modelsEnabled?: boolean }) {
  const statusQuery = useQuery({
    queryKey: ["settings", "orcarouter-sidecar", "status"],
    queryFn: getOrcaRouterSidecarStatus,
  });
  const modelsQuery = useQuery({
    queryKey: ["settings", "orcarouter-sidecar", "models"],
    queryFn: listOrcaRouterSidecarModels,
    enabled: options?.modelsEnabled ?? true,
  });
  const testMutation = useSidecarConnectionTest("orcarouter");
  return { statusQuery, modelsQuery, testMutation };
}

export function useOmniRouteSidecar(options?: { modelsEnabled?: boolean }) {
  const statusQuery = useQuery({
    queryKey: ["settings", "omniroute-sidecar", "status"],
    queryFn: getOmniRouteSidecarStatus,
  });
  const modelsQuery = useQuery({
    queryKey: ["settings", "omniroute-sidecar", "models"],
    queryFn: listOmniRouteSidecarModels,
    enabled: options?.modelsEnabled ?? true,
  });
  const testMutation = useSidecarConnectionTest("omniroute");
  return { statusQuery, modelsQuery, testMutation };
}

export function useOllamaSidecar(options?: { modelsEnabled?: boolean }) {
  const statusQuery = useQuery({
    queryKey: ["settings", "ollama-sidecar", "status"],
    queryFn: getOllamaSidecarStatus,
  });
  const modelsQuery = useQuery({
    queryKey: ["settings", "ollama-sidecar", "models"],
    queryFn: listOllamaSidecarModels,
    enabled: options?.modelsEnabled ?? true,
  });
  const testMutation = useSidecarConnectionTest("ollama");
  return { statusQuery, modelsQuery, testMutation };
}

export function useOpenCodeGoSidecar(options?: { modelsEnabled?: boolean }) {
  const statusQuery = useQuery({
    queryKey: ["settings", "opencode-go-sidecar", "status"],
    queryFn: getOpenCodeGoSidecarStatus,
  });
  const modelsQuery = useQuery({
    queryKey: ["settings", "opencode-go-sidecar", "models"],
    queryFn: listOpenCodeGoSidecarModels,
    enabled: options?.modelsEnabled ?? true,
  });
  const testMutation = useSidecarConnectionTest("opencodeGo");
  return { statusQuery, modelsQuery, testMutation };
}

// M4 model catalogue: per-model context window overrides. The list merges
// dashboard rows with the environment fallback per slug; writes go to one slug.
export function useModelContextWindowOverrides() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const queryKey = ["settings", "model-context-window-overrides"] as const;

  const { data, error, isFetching, isLoading, isPending, isSuccess, refetch } = useQuery({
    queryKey,
    queryFn: getModelContextWindowOverrides,
  });
  const overridesQuery = { data, error, isFetching, isLoading, isPending, isSuccess, refetch };

  const upsertMutation = useMutation({
    mutationFn: ({ slug, contextWindow }: { slug: string; contextWindow: number }) =>
      putModelContextWindowOverride(slug, { contextWindow }),
    onSuccess: () => {
      toast.success(t("settings.modelCatalogue.toasts.saved"));
      void queryClient.invalidateQueries({ queryKey });
    },
    onError: (error: Error) => {
      toast.error(error.message || t("settings.modelCatalogue.toasts.saveFailed"));
    },
  });

  const deleteMutation = useMutation({
    mutationFn: (slug: string) => deleteModelContextWindowOverride(slug),
    onSuccess: () => {
      toast.success(t("settings.modelCatalogue.toasts.removed"));
      void queryClient.invalidateQueries({ queryKey });
    },
    onError: (error: Error) => {
      toast.error(error.message || t("settings.modelCatalogue.toasts.removeFailed"));
    },
  });

  return { overridesQuery, upsertMutation, deleteMutation };
}
