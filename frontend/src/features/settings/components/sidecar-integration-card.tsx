import { createContext, type ReactNode, use, useMemo, useRef, useState } from "react";
import { ExternalLink, Pause, Play, Star, X, type LucideIcon } from "lucide-react";

import { AlertMessage } from "@/components/alert-message";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { DiscoveredModelsBrowser, type DiscoveredModelSummary } from "@/features/settings/components/discovered-models-browser";
import { ExcludedModelsEditor } from "@/features/settings/components/excluded-models-editor";
import { SessionAffinityToggle } from "@/features/settings/components/session-affinity-toggle";
import {
  REASONING_EFFORT_OPTIONS,
  REASONING_EFFORT_UNSET,
} from "@/features/settings/reasoning-effort";
import type {
  DashboardSettings,
  SettingsUpdateRequest,
  SidecarReasoningEffort,
  SidecarModelPrefix,
  ClaudeSidecarRoutingAccount,
  ClaudeSidecarRoutingStrategy,
} from "@/features/settings/schemas";
import { ApiError } from "@/lib/api-client";
import { cn } from "@/lib/utils";
import { OMNIROUTE_ENABLED } from "@/lib/product-capabilities";
import { openaiCompatIntegrationId, isOpenAICompatIntegrationId } from "@/features/settings/openai-compat-endpoints";

export type BuiltInSidecarIntegrationId =
  | "claude"
  | "openrouter"
  | "orcarouter"
  | "omniroute"
  | "ollama"
  | "opencodeGo";

export type SidecarIntegrationId = BuiltInSidecarIntegrationId | `openaiCompat:${string}`;

/**
 * Render props handed to a provider-specific discovered-models browser.
 *
 * Most integrations use the shared {@link DiscoveredModelsBrowser}. A provider
 * whose catalog carries extra routability or privacy semantics supplies its own
 * renderer instead of widening the shared summary type.
 */
export type DiscoveredModelsRenderProps = {
  selectedModels: string[];
  isLoading: boolean;
  /**
   * The card's live enable state, which flips as soon as the operator moves the
   * switch - before the settings save resolves and the server-backed prop
   * catches up. A renderer that gates selectability on enablement must use this
   * rather than the settings prop, or it stays addable through the whole
   * pending-disable window.
   */
  enabled: boolean;
  onAddModel: (modelId: string) => void;
};

type SidecarIntegrationMeta = {
  id: SidecarIntegrationId;
  title: string;
  conflictName: string;
  description: string;
  icon: LucideIcon;
  sectionId: string;
  enableLabel: string;
  enableDescription: string;
  callout: ReactNode;
  baseUrlPlaceholder: string;
  apiKeyPlaceholder: string;
  apiKeyConfigured: boolean;
  managementKeyConfigured?: boolean;
  externalLink?: {
    href: string;
    label: string;
  };
};

type SidecarIntegrationState = {
  enabled: boolean;
  baseUrl: string;
  apiKey: string;
  managementKey: string;
  prefixes: SidecarModelPrefix[];
  fullModels: string[];
  connectTimeout: string;
  requestTimeout: string;
  cacheTtl: string;
  pollInterval: string;
  manualPrefix: string;
  manualFullModel: string;
  defaultReasoningEffort: SidecarReasoningEffort | null;
  inlineError: string | null;
  saveError: string | null;
};

type SidecarIntegrationActions = {
  setEnabled: (enabled: boolean) => void;
  setBaseUrl: (value: string) => void;
  setApiKey: (value: string) => void;
  setManagementKey: (value: string) => void;
  setConnectTimeout: (value: string) => void;
  setRequestTimeout: (value: string) => void;
  setCacheTtl: (value: string) => void;
  setPollInterval: (value: string) => void;
  setManualPrefix: (value: string) => void;
  setManualFullModel: (value: string) => void;
  addPrefix: () => void;
  removePrefix: (prefix: string) => void;
  setPrefixStrip: (prefix: string, strip: boolean) => void;
  addFullModel: (modelId?: string) => void;
  removeFullModel: (modelId: string) => void;
  /** Toggle this integration as the model's starred default route. */
  toggleFullModelStar: (modelId: string) => void;
  setDefaultReasoningEffort: (effort: SidecarReasoningEffort | null) => void;
  persistField: () => void;
  addApiKey: () => void;
  addManagementKey: () => void;
};

type SidecarIntegrationContextValue = {
  settings: DashboardSettings;
  busy: boolean;
  meta: SidecarIntegrationMeta;
  state: SidecarIntegrationState;
  actions: SidecarIntegrationActions;
  models: {
    rows: DiscoveredModelSummary[];
    isLoading: boolean;
    render?: (props: DiscoveredModelsRenderProps) => ReactNode;
  };
  form: {
    isValid: boolean;
    hasConflict: boolean;
    conflictMessage: string | null;
    savePending: boolean;
  };
  /** Lower-cased full models this card is the starred default route for. */
  starredFullModels: ReadonlySet<string>;
};

type SidecarIntegrationCardProviderProps = {
  settings: DashboardSettings;
  busy: boolean;
  meta: SidecarIntegrationMeta;
  initial: {
    enabled: boolean;
    baseUrl: string;
    prefixes: SidecarModelPrefix[];
    fullModels: string[];
    connectTimeout: number;
    requestTimeout: number;
    cacheTtl: number;
    pollInterval?: number;
    defaultReasoningEffort?: SidecarReasoningEffort | null;
  };
  models: {
    rows: DiscoveredModelSummary[];
    isLoading: boolean;
    render?: (props: DiscoveredModelsRenderProps) => ReactNode;
  };
  onSave: (patch: Partial<SettingsUpdateRequest>) => Promise<DashboardSettings | void>;
  onTestConnection: () => Promise<unknown>;
  buildPatch: (state: {
    baseUrl: string;
    apiKey: string;
    managementKey: string;
    prefixes: SidecarModelPrefix[];
    fullModels: string[];
    connectTimeout: number;
    requestTimeout: number;
    cacheTtl: number;
    pollInterval: number | null;
  }) => Partial<SettingsUpdateRequest>;
  buildEnablePatch: (enabled: boolean) => Partial<SettingsUpdateRequest>;
  /**
   * Optional: integrations whose backend exposes no reasoning-effort field omit
   * this and do not render {@link ReasoningEffort}.
   */
  buildEffortPatch?: (
    effort: SidecarReasoningEffort | null,
  ) => Partial<SettingsUpdateRequest>;
  children: ReactNode;
};

const INTEGRATION_NAMES: Record<BuiltInSidecarIntegrationId, string> = {
  claude: "CLIProxyAPI",
  openrouter: "OpenRouter",
  orcarouter: "OrcaRouter",
  omniroute: "OmniRoute",
  ollama: "Ollama",
  opencodeGo: "OpenCode Go",
};

function ownerNameFor(id: SidecarIntegrationId, settings: DashboardSettings): string {
  if (isOpenAICompatIntegrationId(id)) {
    const endpointId = id.slice("openaiCompat:".length);
    return settings.openaiCompatEndpoints?.find((endpoint) => endpoint.id === endpointId)?.name ?? "OpenAI-compat";
  }
  return INTEGRATION_NAMES[id];
}

/**
 * The backend provider key this card's integration is stored under in the
 * full-model star map (``openai_compat:<id>`` and ``opencode_go`` differ from
 * the camelCase frontend ids).
 */
function backendProviderKey(id: SidecarIntegrationId): string {
  if (isOpenAICompatIntegrationId(id)) {
    return `openai_compat:${id.slice("openaiCompat:".length)}`;
  }
  return id === "opencodeGo" ? "opencode_go" : id;
}

const SidecarIntegrationContext = createContext<SidecarIntegrationContextValue | null>(null);

function useSidecarIntegration() {
  const value = use(SidecarIntegrationContext);
  if (!value) {
    throw new Error("SidecarIntegrationCard subcomponents must be used inside Provider");
  }
  return value;
}

function normalizePrefixes(prefixes: SidecarModelPrefix[]): SidecarModelPrefix[] {
  const seen = new Set<string>();
  const next: SidecarModelPrefix[] = [];
  for (const entry of prefixes) {
    const prefix = entry.prefix.trim().toLowerCase();
    if (!prefix || seen.has(prefix)) {
      continue;
    }
    seen.add(prefix);
    next.push({ prefix, strip: entry.strip });
  }
  return next;
}

function normalizeFullModels(models: string[]): string[] {
  const seen = new Set<string>();
  const next: string[] = [];
  for (const model of models) {
    const trimmed = model.trim();
    const key = trimmed.toLowerCase();
    if (!trimmed || seen.has(key)) {
      continue;
    }
    seen.add(key);
    next.push(trimmed);
  }
  return next;
}

type IntegrationValues = {
  id: SidecarIntegrationId;
  name: string;
  prefixes: SidecarModelPrefix[];
  fullModels: string[];
};

function integrationValues(settings: DashboardSettings, current?: IntegrationValues): IntegrationValues[] {
  const values: IntegrationValues[] = [
    {
      id: "claude",
      name: INTEGRATION_NAMES.claude,
      prefixes: settings.claudeSidecarModelPrefixes ?? [],
      fullModels: settings.claudeSidecarFullModels ?? [],
    },
    {
      id: "openrouter",
      name: INTEGRATION_NAMES.openrouter,
      prefixes: settings.openrouterSidecarModelPrefixes ?? [],
      fullModels: settings.openrouterSidecarFullModels ?? [],
    },
    {
      id: "orcarouter",
      name: INTEGRATION_NAMES.orcarouter,
      prefixes: settings.orcarouterSidecarModelPrefixes ?? [],
      fullModels: settings.orcarouterSidecarFullModels ?? [],
    },
    // OmniRoute is omitted while its capability is disabled: it owns no routes,
    // so it must never be named as a conflicting owner in the UI.
    ...(OMNIROUTE_ENABLED
      ? [
          {
            id: "omniroute" as const,
            name: INTEGRATION_NAMES.omniroute,
            prefixes: settings.omnirouteSidecarModelPrefixes ?? [],
            fullModels: settings.omnirouteSidecarFullModels ?? settings.omnirouteSidecarSelectedModels ?? [],
          },
        ]
      : []),
    {
      id: "ollama",
      name: INTEGRATION_NAMES.ollama,
      prefixes: settings.ollamaSidecarModelPrefixes ?? [],
      fullModels: settings.ollamaSidecarFullModels ?? [],
    },
    {
      id: "opencodeGo",
      name: INTEGRATION_NAMES.opencodeGo,
      prefixes: settings.opencodeGoSidecarModelPrefixes ?? [],
      fullModels: settings.opencodeGoSidecarFullModels ?? [],
    },
    ...(settings.openaiCompatEndpoints ?? []).map((endpoint) => ({
      id: openaiCompatIntegrationId(endpoint.id),
      name: endpoint.name,
      prefixes: endpoint.modelPrefixes ?? [],
      fullModels: endpoint.fullModels ?? [],
    })),
  ];
  if (!current) {
    return values;
  }
  return values.map((value) => (value.id === current.id ? current : value));
}

function findDuplicateOwner(params: {
  settings: DashboardSettings;
  currentId: SidecarIntegrationId;
  value: string;
  currentPrefixes?: SidecarModelPrefix[];
  currentFullModels?: string[];
}): string | null {
  const key = params.value.trim().toLowerCase();
  if (!key) {
    return null;
  }
  const values = integrationValues(params.settings, {
    id: params.currentId,
    name: ownerNameFor(params.currentId, params.settings),
    prefixes: params.currentPrefixes ?? [],
    fullModels: params.currentFullModels ?? [],
  });
  for (const integration of values) {
    if (integration.id === params.currentId) {
      continue;
    }
    // Only prefixes stay unique across cards: the same full model may be
    // configured on several integrations, with the star map deciding which
    // card is the model's default route.
    if (integration.prefixes.some((entry) => entry.prefix.toLowerCase() === key)) {
      return integration.name;
    }
  }
  return null;
}

function currentConflict(settings: DashboardSettings, current: IntegrationValues): {
  kind: "prefix";
  value: string;
  owner: string;
} | null {
  for (const prefix of current.prefixes) {
    const owner = findDuplicateOwner({
      settings,
      currentId: current.id,
      value: prefix.prefix,
      currentPrefixes: current.prefixes,
      currentFullModels: current.fullModels,
    });
    if (owner) {
      return { kind: "prefix", value: prefix.prefix, owner };
    }
  }
  return null;
}

function conflictLabel(kind: "prefix" | "full_model") {
  return kind === "prefix" ? "Prefix" : "Full model";
}

function conflictMessage(kind: "prefix" | "full_model", value: string, owner: string) {
  return `${conflictLabel(kind)} ${value} is already used by ${owner}.`;
}

function backendConflictMessage(error: unknown, currentName: string): string | null {
  if (!(error instanceof ApiError)) {
    return null;
  }
  const errorDetails = error.details;
  const details =
    typeof errorDetails === "object" && errorDetails !== null && "details" in errorDetails
      ? (errorDetails as { details?: unknown }).details
      : errorDetails;
  if (typeof details !== "object" || details === null) {
    return null;
  }
  const conflict = details as Record<string, unknown>;
  if (conflict.code !== "sidecar_routing_conflict") {
    return null;
  }
  const kind = conflict.kind === "full_model" ? "full_model" : conflict.kind === "prefix" ? "prefix" : null;
  const value = typeof conflict.value === "string" ? conflict.value : null;
  const owner = typeof conflict.owning_integration === "string" ? conflict.owning_integration : null;
  const challenger =
    typeof conflict.challenging_integration === "string" ? conflict.challenging_integration : currentName;
  if (!kind || !value || !owner) {
    return null;
  }
  return `${conflictLabel(kind)} ${value} conflicts with ${owner} while saving ${challenger}.`;
}

function SidecarIntegrationCardProvider({
  settings,
  busy,
  meta,
  initial,
  models,
  onSave,
  onTestConnection,
  buildPatch,
  buildEnablePatch,
  buildEffortPatch,
  children,
}: SidecarIntegrationCardProviderProps) {
  // Enable state has two writers: the operator's switch and the server. The
  // local value is only meaningful while the operator has an outstanding change
  // the server has not confirmed yet; otherwise the server value is
  // authoritative, so a refresh that enables a card which mounted disabled is
  // adopted instead of being pinned to the seed value forever.
  //
  // `against` is the server value the intent was formed from, so the intent
  // survives re-renders that still carry that pre-change value. `retired` is
  // what closes the ABA hole: once the server reports anything different, the
  // intent is finished for good. Merely *ignoring* a mismatched intent would
  // let it resurrect later, when the server happened to swing back to
  // `against` - e.g. on -> local disable -> server confirms off -> server
  // re-enables would snap back to disabled.
  //
  // Retirement is computed during render rather than in an effect: an effect
  // would leave one render showing the stale value, which for this control is
  // exactly the flicker back to "addable" mid-disable that we already fixed.
  const [enableIntent, setEnableIntent] = useState<{
    value: boolean;
    against: boolean;
    retired: boolean;
  } | null>(null);
  const intentPending =
    enableIntent !== null && !enableIntent.retired && enableIntent.against === initial.enabled;
  if (enableIntent !== null && !enableIntent.retired && enableIntent.against !== initial.enabled) {
    // The server moved off the value this intent was formed against, so it has
    // been answered. Retire it permanently.
    setEnableIntent({ ...enableIntent, retired: true });
  }
  const enabled = intentPending ? enableIntent.value : initial.enabled;
  const [baseUrl, setBaseUrl] = useState(initial.baseUrl);
  const [apiKey, setApiKey] = useState("");
  const [managementKey, setManagementKey] = useState("");
  const [prefixes, setPrefixes] = useState(() => normalizePrefixes(initial.prefixes));
  const [fullModels, setFullModels] = useState(() => normalizeFullModels(initial.fullModels));
  const [connectTimeout, setConnectTimeout] = useState(String(initial.connectTimeout));
  const [requestTimeout, setRequestTimeout] = useState(String(initial.requestTimeout));
  const [cacheTtl, setCacheTtl] = useState(String(initial.cacheTtl));
  const [pollInterval, setPollInterval] = useState(String(initial.pollInterval ?? 0));
  const localCollectionsVersion = useRef(settings.version);
  const [manualPrefix, setManualPrefix] = useState("");
  const [manualFullModel, setManualFullModel] = useState("");
  const [defaultReasoningEffort, setDefaultReasoningEffortState] = useState<
    SidecarReasoningEffort | null
  >(initial.defaultReasoningEffort ?? null);
  const [inlineError, setInlineError] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [savePending, setSavePending] = useState(false);

  // The star map lives in dashboard settings; this card reads it through the
  // settings prop and writes it by sending the whole map with its next save.
  // The provider key, not the frontend id, is what the backend stores stars
  // under (``openai_compat:<id>`` and ``opencode_go`` differ from camelCase).
  const backendKey = backendProviderKey(meta.id);
  const storedStars = useMemo(() => settings.sidecarFullModelStars ?? {}, [settings.sidecarFullModelStars]);
  const starredFullModels = useMemo(() => {
    const starred = new Set<string>();
    for (const [model, provider] of Object.entries(storedStars)) {
      if (provider === backendKey) {
        starred.add(model);
      }
    }
    return starred;
  }, [backendKey, storedStars]);

  const parsedConnectTimeout = Number(connectTimeout);
  const parsedRequestTimeout = Number(requestTimeout);
  const parsedCacheTtl = Number(cacheTtl);
  const parsedPollInterval = Number(pollInterval);
  const current = useMemo(
    () => ({
      id: meta.id,
      name: meta.conflictName,
      prefixes,
      fullModels,
    }),
    [fullModels, meta.conflictName, meta.id, prefixes],
  );
  const conflict = useMemo(() => currentConflict(settings, current), [current, settings]);
  const conflictText = conflict ? conflictMessage(conflict.kind, conflict.value, conflict.owner) : null;
  const formValid =
    baseUrl.trim().length > 0 &&
    (meta.id !== "claude" || prefixes.length > 0) &&
    Number.isFinite(parsedConnectTimeout) &&
    parsedConnectTimeout > 0 &&
    Number.isFinite(parsedRequestTimeout) &&
    parsedRequestTimeout > 0 &&
    Number.isFinite(parsedCacheTtl) &&
    parsedCacheTtl >= 0 &&
    (initial.pollInterval === undefined || (Number.isFinite(parsedPollInterval) && parsedPollInterval > 0));

  type PersistOverrides = {
    prefixes?: SidecarModelPrefix[];
    fullModels?: string[];
    apiKey?: string;
    managementKey?: string;
    /** Replacement star map to submit with this save (absent = keep stored). */
    sidecarFullModelStars?: Record<string, string>;
  };

  const persistConfig = async (overrides: PersistOverrides = {}) => {
    const nextPrefixes = overrides.prefixes ?? prefixes;
    const nextFullModels = overrides.fullModels ?? fullModels;
    const hasConflict = Boolean(currentConflict(settings, { id: meta.id, name: meta.conflictName, prefixes: nextPrefixes, fullModels: nextFullModels }));
    if (!formValid || hasConflict) {
      return;
    }
    setSaveError(null);
    setSavePending(true);
    try {
      const saved = await onSave({
        ...buildPatch({
          baseUrl: baseUrl.trim(),
          apiKey: (overrides.apiKey ?? "").trim(),
          managementKey: (overrides.managementKey ?? "").trim(),
          prefixes: nextPrefixes,
          fullModels: nextFullModels,
          connectTimeout: parsedConnectTimeout,
          requestTimeout: parsedRequestTimeout,
          cacheTtl: parsedCacheTtl,
          pollInterval: initial.pollInterval === undefined ? null : parsedPollInterval,
        }),
        // A present map replaces the stored one server-side (filtered against
        // the cards this save configures), so full-model and star edits ride
        // the same save. Unrelated saves omit the field and keep stored stars.
        ...(overrides.sidecarFullModelStars !== undefined
          ? { sidecarFullModelStars: overrides.sidecarFullModelStars }
          : {}),
        ...(localCollectionsVersion.current === undefined
          ? {}
          : { expectedVersion: localCollectionsVersion.current }),
      });
      if (saved && typeof saved.version === "number") {
        localCollectionsVersion.current = saved.version;
      }
      await onTestConnection().catch(() => null);
    } catch (error) {
      setSaveError(
        backendConflictMessage(error, meta.conflictName) ??
          (error instanceof Error ? error.message : "Failed to save settings"),
      );
    } finally {
      setSavePending(false);
    }
  };

  const setEnabled = (nextEnabled: boolean) => {
    setEnableIntent({ value: nextEnabled, against: initial.enabled, retired: false });
    void onSave(buildEnablePatch(nextEnabled));
  };

  const setDefaultReasoningEffort = (effort: SidecarReasoningEffort | null) => {
    if (!buildEffortPatch) {
      return;
    }
    setDefaultReasoningEffortState(effort);
    void onSave(buildEffortPatch(effort));
  };

  const addPrefix = () => {
    const prefix = manualPrefix.trim().toLowerCase();
    if (!prefix) {
      return;
    }
    const owner = findDuplicateOwner({
      settings,
      currentId: meta.id,
      value: prefix,
      currentPrefixes: prefixes,
      currentFullModels: fullModels,
    });
    if (owner) {
      setInlineError(conflictMessage("prefix", prefix, owner));
      return;
    }
    setInlineError(null);
    const nextPrefixes = normalizePrefixes([...prefixes, { prefix, strip: false }]);
    setPrefixes(nextPrefixes);
    setManualPrefix("");
    void persistConfig({ prefixes: nextPrefixes });
  };

  const removePrefix = (prefix: string) => {
    const nextPrefixes = prefixes.filter((entry) => entry.prefix !== prefix);
    setPrefixes(nextPrefixes);
    void persistConfig({ prefixes: nextPrefixes });
  };

  const setPrefixStrip = (prefix: string, strip: boolean) => {
    const nextPrefixes = prefixes.map((entry) => (entry.prefix === prefix ? { ...entry, strip } : entry));
    setPrefixes(nextPrefixes);
    void persistConfig({ prefixes: nextPrefixes });
  };

  const addFullModel = (modelId?: string) => {
    const fullModel = (modelId ?? manualFullModel).trim();
    if (!fullModel) {
      return;
    }
    const key = fullModel.toLowerCase();
    // Duplicates across cards are allowed; the star map routes them. A model
    // no other card lists is starred here on arrival, so a first add keeps
    // today's "new model routes to the card that got it" behavior; a model
    // another card already carries lands unstarred and only joins pools.
    const nextFullModels = normalizeFullModels([...fullModels, fullModel]);
    const otherCardHasIt = integrationValues(settings, {
      id: meta.id,
      name: meta.conflictName,
      prefixes,
      fullModels: nextFullModels,
    }).some(
      (integration) =>
        integration.id !== meta.id && integration.fullModels.some((model) => model.toLowerCase() === key),
    );
    const nextStars = { ...storedStars };
    if (!otherCardHasIt && nextStars[key] === undefined) {
      nextStars[key] = backendKey;
    }
    setInlineError(null);
    setFullModels(nextFullModels);
    if (!modelId) {
      setManualFullModel("");
    }
    void persistConfig({ fullModels: nextFullModels, sidecarFullModelStars: nextStars });
  };

  const removeFullModel = (modelId: string) => {
    const nextFullModels = fullModels.filter((candidate) => candidate !== modelId);
    // Removing the starred entry leaves the model unrouted-by-default (the
    // documented rule); a star another card holds survives untouched.
    const key = modelId.trim().toLowerCase();
    const nextStars = { ...storedStars };
    if (nextStars[key] === backendKey) {
      delete nextStars[key];
    }
    setFullModels(nextFullModels);
    void persistConfig({ fullModels: nextFullModels, sidecarFullModelStars: nextStars });
  };

  const toggleFullModelStar = (modelId: string) => {
    const key = modelId.trim().toLowerCase();
    if (!key) {
      return;
    }
    const nextStars = { ...storedStars };
    if (nextStars[key] === backendKey) {
      delete nextStars[key];
    } else {
      // Exactly one star per model: starring here moves the star off any
      // other card, making this integration the model's default route.
      nextStars[key] = backendKey;
    }
    void persistConfig({ sidecarFullModelStars: nextStars });
  };

  const persistField = () => {
    void persistConfig();
  };

  const addApiKey = () => {
    const key = apiKey.trim();
    if (!key) {
      return;
    }
    setApiKey("");
    void persistConfig({ apiKey: key });
  };

  const addManagementKey = () => {
    const key = managementKey.trim();
    if (!key) {
      return;
    }
    setManagementKey("");
    void persistConfig({ managementKey: key });
  };

  const value: SidecarIntegrationContextValue = {
    settings,
    busy,
    meta,
    state: {
      enabled,
      baseUrl,
      apiKey,
      managementKey,
      prefixes,
      fullModels,
      connectTimeout,
      requestTimeout,
      cacheTtl,
      pollInterval,
      manualPrefix,
      manualFullModel,
      defaultReasoningEffort,
      inlineError,
      saveError,
    },
    actions: {
      setEnabled,
      setBaseUrl,
      setApiKey,
      setManagementKey,
      setConnectTimeout,
      setRequestTimeout,
      setCacheTtl,
      setPollInterval,
      setManualPrefix,
      setManualFullModel,
      addPrefix,
      removePrefix,
      setPrefixStrip,
      addFullModel,
      removeFullModel,
      toggleFullModelStar,
      setDefaultReasoningEffort,
      persistField,
      addApiKey,
      addManagementKey,
    },
    models,
    form: {
      isValid: formValid,
      hasConflict: Boolean(conflict),
      conflictMessage: conflictText,
      savePending,
    },
    starredFullModels,
  };

  return <SidecarIntegrationContext value={value}>{children}</SidecarIntegrationContext>;
}

function Frame({ children, bare = false }: { children: ReactNode; bare?: boolean }) {
  const { meta } = useSidecarIntegration();
  if (bare) {
    return (
      <div id={meta.sectionId} className="scroll-mt-24 space-y-5">
        {children}
      </div>
    );
  }
  return (
    <section id={meta.sectionId} className="scroll-mt-24 rounded-xl border bg-card p-5 shadow-[var(--shadow-sm)] sm:p-6">
      <div className="space-y-5">{children}</div>
    </section>
  );
}

function Header() {
  const { busy, meta, state, actions } = useSidecarIntegration();
  const Icon = meta.icon;
  return (
    <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
      <div className="flex min-w-0 items-start gap-3">
        <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-primary/12 text-primary ring-1 ring-primary/20">
          <Icon className="h-4 w-4" aria-hidden="true" />
        </div>
        <div className="min-w-0">
          <h3 className="text-base font-semibold leading-tight tracking-tight">{meta.title}</h3>
          <p className="mt-1 text-sm leading-relaxed text-muted-foreground">{meta.description}</p>
        </div>
      </div>
      <div className="flex items-center gap-3">
        {meta.externalLink ? (
          <Button asChild type="button" size="sm" variant="outline" className="h-8 gap-1.5 text-xs">
            <a href={meta.externalLink.href} target="_blank" rel="noopener noreferrer">
              {meta.externalLink.label}
              <ExternalLink className="size-3" aria-hidden="true" />
            </a>
          </Button>
        ) : null}
        <label
          className={`flex items-center gap-2.5 rounded-lg border px-3 py-1.5 text-sm font-medium transition-colors ${
            state.enabled
              ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-800 dark:text-emerald-200"
              : "bg-background/40 text-muted-foreground"
          }`}
          htmlFor={`${meta.sectionId}-enable`}
        >
          {state.enabled ? "Enabled" : "Disabled"}
          <Switch
            id={`${meta.sectionId}-enable`}
            aria-label={meta.enableLabel}
            checked={state.enabled}
            disabled={busy}
            onCheckedChange={(checked) => actions.setEnabled(checked)}
          />
        </label>
      </div>
    </div>
  );
}

function Callout() {
  const { meta } = useSidecarIntegration();
  return (
    <div className="space-y-1 rounded-lg border border-primary/20 bg-primary/6 px-4 py-3 text-sm leading-relaxed text-muted-foreground">
      <p className="font-medium text-foreground">{meta.enableDescription}</p>
      <p>{meta.callout}</p>
    </div>
  );
}

/**
 * Two-column grid of {@link Panel}s on wide screens, single column below.
 * Panels stretch to the row height so neighbours line up.
 */
function Fields({ children }: { children: ReactNode }) {
  return <div className="@container grid gap-4 @3xl:grid-cols-2">{children}</div>;
}

/** Titled, bordered group inside {@link Fields}. `span="full"` takes the whole row. */
function Panel({
  title,
  description,
  span,
  children,
}: {
  title: string;
  description?: ReactNode;
  span?: "full";
  children: ReactNode;
}) {
  return (
    <section
      aria-label={title}
      className={cn(
        "flex min-w-0 flex-col gap-4 rounded-lg border bg-background/40 p-4",
        span === "full" && "@3xl:col-span-2",
      )}
    >
      <div>
        <h4 className="text-sm font-semibold">{title}</h4>
        {description ? <p className="mt-0.5 text-[13px] leading-relaxed text-muted-foreground">{description}</p> : null}
      </div>
      {children}
    </section>
  );
}

function BaseUrl() {
  const { busy, meta, state, actions } = useSidecarIntegration();
  return (
    <label className="block space-y-1.5 text-sm font-medium" htmlFor={`${meta.sectionId}-base-url`}>
      Base URL
      <Input
        id={`${meta.sectionId}-base-url`}
        value={state.baseUrl}
        onChange={(event) => actions.setBaseUrl(event.target.value)}
        onBlur={() => actions.persistField()}
        onKeyDown={(event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            actions.persistField();
          }
        }}
        placeholder={meta.baseUrlPlaceholder}
        disabled={busy}
        className="h-9 font-mono text-sm"
      />
    </label>
  );
}

function Secrets({ showManagementKey = false }: { showManagementKey?: boolean }) {
  const { busy, meta, state, actions, form } = useSidecarIntegration();
  return (
    <div className="grid gap-4">
      <label className="block space-y-1.5 text-sm font-medium" htmlFor={`${meta.sectionId}-api-key`}>
        API key
        <div className="flex gap-2">
          <Input
            id={`${meta.sectionId}-api-key`}
            type="password"
            value={state.apiKey}
            onChange={(event) => actions.setApiKey(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                actions.addApiKey();
              }
            }}
            placeholder={meta.apiKeyConfigured ? "Configured" : meta.apiKeyPlaceholder}
            disabled={busy}
            className="h-9 text-sm"
          />
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="h-9 shrink-0 text-xs"
            disabled={busy || !state.apiKey.trim() || form.savePending}
            onClick={() => actions.addApiKey()}
          >
            Add API key
          </Button>
        </div>
        <span className="block text-[13px] font-normal leading-relaxed text-muted-foreground">Adding a key overwrites the stored key. Saved keys are encrypted and never shown again.</span>
      </label>
      {showManagementKey ? (
        <label className="block space-y-1.5 text-sm font-medium" htmlFor={`${meta.sectionId}-management-key`}>
          Management key
          <div className="flex gap-2">
            <Input
              id={`${meta.sectionId}-management-key`}
              type="password"
              value={state.managementKey}
              onChange={(event) => actions.setManagementKey(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") {
                  event.preventDefault();
                  actions.addManagementKey();
                }
              }}
              placeholder={meta.managementKeyConfigured ? "Configured" : "Not configured"}
              disabled={busy}
              className="h-9 text-sm"
            />
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="h-9 shrink-0 text-xs"
              disabled={busy || !state.managementKey.trim() || form.savePending}
              onClick={() => actions.addManagementKey()}
            >
              Add management key
            </Button>
          </div>
          <span className="block text-[13px] font-normal leading-relaxed text-muted-foreground">
            Must match <code className="rounded bg-muted px-1 py-0.5 font-mono text-xs">remote-management.secret-key</code>.
          </span>
        </label>
      ) : null}
    </div>
  );
}

function Prefixes() {
  const { busy, meta, state, actions } = useSidecarIntegration();
  return (
    <div className="space-y-3">
      <div>
        <p className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Model prefixes</p>
        <p className="mt-0.5 text-[13px] leading-relaxed text-muted-foreground">
          Full model names take precedence over prefixes across all integrations.
        </p>
      </div>
      <div className="flex gap-2">
        <Input
          aria-label={`New prefix for ${meta.title}`}
          value={state.manualPrefix}
          onChange={(event) => actions.setManualPrefix(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              actions.addPrefix();
            }
          }}
          placeholder="provider/ or cp-"
          disabled={busy}
          className="h-9 font-mono text-sm"
        />
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="h-9 shrink-0 text-xs"
          disabled={busy || !state.manualPrefix.trim()}
          onClick={actions.addPrefix}
        >
          Add prefix
        </Button>
      </div>
      {state.inlineError ? <p className="text-sm font-medium text-destructive">{state.inlineError}</p> : null}
      <div className="space-y-2">
        {state.prefixes.length === 0 ? (
          <p className="text-[13px] text-muted-foreground">No prefixes configured.</p>
        ) : null}
        {state.prefixes.map((entry) => (
          <div key={entry.prefix} className="flex flex-wrap items-center justify-between gap-2 rounded-md border bg-card px-3 py-2">
            <span className="font-mono text-sm">{entry.prefix}</span>
            <div className="flex items-center gap-3">
              <label className="flex items-center gap-2 text-[13px] text-muted-foreground">
                <Checkbox
                  aria-label={`Remove prefix ${entry.prefix} before forwarding`}
                  checked={entry.strip}
                  disabled={busy}
                  onCheckedChange={(checked) => actions.setPrefixStrip(entry.prefix, checked === true)}
                />
                Remove before forwarding
              </label>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                className="h-7 px-2 text-xs"
                disabled={busy || (meta.id === "claude" && state.prefixes.length <= 1)}
                onClick={() => actions.removePrefix(entry.prefix)}
              >
                <X className="size-3" aria-hidden="true" />
                <span className="sr-only">Remove {entry.prefix}</span>
              </Button>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

function FullModels() {
  const { busy, meta, state, actions, form, starredFullModels } = useSidecarIntegration();
  return (
    <div className="space-y-3" aria-label={`Configured full models for ${meta.title}`}>
      <div>
        <p className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Full models</p>
        <p className="mt-0.5 text-[13px] leading-relaxed text-muted-foreground">
          Exact model IDs route to this integration first and are forwarded unchanged. The same model may sit on
          several integrations; the starred one is its default route, and unstarred entries stay available to alias
          pools.
        </p>
      </div>
      <div className="flex gap-2">
        <Input
          aria-label={`New full model for ${meta.title}`}
          value={state.manualFullModel}
          onChange={(event) => actions.setManualFullModel(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              actions.addFullModel();
            }
          }}
          placeholder="provider/model-id"
          disabled={busy}
          className="h-9 font-mono text-sm"
        />
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="h-9 shrink-0 text-xs"
          disabled={busy || !state.manualFullModel.trim()}
          onClick={() => actions.addFullModel()}
        >
          Add full model
        </Button>
      </div>
      {form.conflictMessage ? <p className="text-sm font-medium text-destructive">{form.conflictMessage}</p> : null}
      {state.fullModels.length > 0 ? (
        <div className="flex flex-wrap gap-2">
          {state.fullModels.map((modelId) => {
            const starred = starredFullModels.has(modelId.trim().toLowerCase());
            return (
              <div
                key={modelId}
                className="inline-flex items-center gap-1 rounded-full border border-primary/25 bg-primary/8 py-1 pl-2 pr-1 font-mono text-xs text-foreground"
              >
                <button
                  type="button"
                  className="rounded-full p-0.5 transition-colors hover:text-amber-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-primary"
                  disabled={busy}
                  aria-pressed={starred}
                  aria-label={
                    starred
                      ? `Unstar ${modelId}: it stops being this integration's default route`
                      : `Star ${modelId}: make this integration its default route`
                  }
                  title={starred ? "Default route (click to unstar)" : "Not the default route (click to star)"}
                  onClick={() => actions.toggleFullModelStar(modelId)}
                >
                  <Star
                    className={`size-3.5 shrink-0 ${starred ? "fill-amber-400 text-amber-500" : "text-muted-foreground"}`}
                    aria-hidden="true"
                  />
                </button>
                {/* Text, not a button: the model id is selectable and copyable. */}
                <span className="select-all py-0.5">{modelId}</span>
                <button
                  type="button"
                  className="rounded-full p-0.5 transition-colors hover:text-destructive focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-destructive"
                  disabled={busy}
                  aria-label={`Remove ${modelId}`}
                  onClick={() => actions.removeFullModel(modelId)}
                >
                  <X className="size-3.5 shrink-0" aria-hidden="true" />
                </button>
              </div>
            );
          })}
        </div>
      ) : (
        <p className="text-[13px] text-muted-foreground">No full models configured.</p>
      )}
    </div>
  );
}

function DiscoveredModels() {
  const { actions, models, state } = useSidecarIntegration();
  if (models.render) {
    return models.render({
      selectedModels: state.fullModels,
      isLoading: models.isLoading,
      enabled: state.enabled,
      onAddModel: actions.addFullModel,
    });
  }
  return (
    <DiscoveredModelsBrowser
      models={models.rows}
      selectedModels={state.fullModels}
      isLoading={models.isLoading}
      onAddModel={actions.addFullModel}
    />
  );
}

function Timeouts({ showPollInterval = false }: { showPollInterval?: boolean }) {
  const { busy, meta, state, actions } = useSidecarIntegration();
  const persistOnEnter = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Enter") {
      event.preventDefault();
      actions.persistField();
    }
  };
  return (
    <div className="grid gap-4 sm:grid-cols-2">
      {showPollInterval ? (
        <label className="block space-y-1.5 text-sm font-medium" htmlFor={`${meta.sectionId}-poll-interval`}>
          Poll interval (s)
          <Input
            id={`${meta.sectionId}-poll-interval`}
            type="number"
            min={5}
            step={5}
            value={state.pollInterval}
            disabled={busy}
            onChange={(event) => actions.setPollInterval(event.target.value)}
            onBlur={() => actions.persistField()}
            onKeyDown={persistOnEnter}
            className="h-9 text-sm tabular-nums"
          />
        </label>
      ) : null}
      <label className="block space-y-1.5 text-sm font-medium" htmlFor={`${meta.sectionId}-connect-timeout`}>
        Connect timeout (s)
        <Input
          id={`${meta.sectionId}-connect-timeout`}
          type="number"
          min={0.1}
          step={0.1}
          value={state.connectTimeout}
          disabled={busy}
          onChange={(event) => actions.setConnectTimeout(event.target.value)}
          onBlur={() => actions.persistField()}
          onKeyDown={persistOnEnter}
          className="h-9 text-sm tabular-nums"
        />
      </label>
      <label className="block space-y-1.5 text-sm font-medium" htmlFor={`${meta.sectionId}-request-timeout`}>
        Request timeout (s)
        <Input
          id={`${meta.sectionId}-request-timeout`}
          type="number"
          min={1}
          step={1}
          value={state.requestTimeout}
          disabled={busy}
          onChange={(event) => actions.setRequestTimeout(event.target.value)}
          onBlur={() => actions.persistField()}
          onKeyDown={persistOnEnter}
          className="h-9 text-sm tabular-nums"
        />
      </label>
      <label className="block space-y-1.5 text-sm font-medium" htmlFor={`${meta.sectionId}-cache-ttl`}>
        Model cache TTL (s)
        <Input
          id={`${meta.sectionId}-cache-ttl`}
          type="number"
          min={0}
          step={1}
          value={state.cacheTtl}
          disabled={busy}
          onChange={(event) => actions.setCacheTtl(event.target.value)}
          onBlur={() => actions.persistField()}
          onKeyDown={persistOnEnter}
          className="h-9 text-sm tabular-nums"
        />
      </label>
    </div>
  );
}

function ReasoningEffort() {
  const { busy, meta, state, actions } = useSidecarIntegration();
  return (
    <label className="block space-y-1.5 text-sm font-medium" htmlFor={`${meta.sectionId}-default-effort`}>
      Reasoning effort override
      <Select
        value={state.defaultReasoningEffort ?? REASONING_EFFORT_UNSET}
        onValueChange={(value) =>
          actions.setDefaultReasoningEffort(
            value === REASONING_EFFORT_UNSET ? null : (value as SidecarReasoningEffort),
          )
        }
      >
        <SelectTrigger id={`${meta.sectionId}-default-effort`} className="h-9 w-full text-sm" disabled={busy}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={REASONING_EFFORT_UNSET}>Use client / model default</SelectItem>
          {REASONING_EFFORT_OPTIONS.map((option) => (
            <SelectItem key={option.value} value={option.value}>
              {option.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <span className="block text-[13px] font-normal leading-relaxed text-muted-foreground">
        Forces this effort on every request, overriding what the client sends (an explicit model-name suffix still wins).
      </span>
    </label>
  );
}

type RoutingProps = {
  strategy?: ClaudeSidecarRoutingStrategy | null;
  sessionAffinity?: boolean | null;
  accounts: ClaudeSidecarRoutingAccount[];
  pendingPausedFor?: (name: string) => boolean | undefined;
  busy: boolean;
  isLoading?: boolean;
  message?: string | null;
  onStrategyChange: (strategy: ClaudeSidecarRoutingStrategy) => void;
  onSessionAffinityChange: (enabled: boolean) => void;
  onPriorityChange: (name: string, priority: number) => void;
  onPausedChange: (name: string, paused: boolean) => void;
  onExcludedModelsChange: (name: string, excludedModels: string[]) => void;
};

type PriorityInputProps = {
  account: ClaudeSidecarRoutingAccount;
  disabled: boolean;
  onCommit: (priority: number) => void;
};

function PriorityInput({ account, disabled, onCommit }: PriorityInputProps) {
  const [value, setValue] = useState(String(account.priority));
  // `lastCommitted` is the value most recently sent (or received), so a blur
  // that changes nothing is not re-sent. When the server value moves (another
  // tab, a refetch) the draft is reset during render, keyed on the last prop
  // seen, rather than in an effect, so stale text never reaches the DOM.
  const [lastCommitted, setLastCommitted] = useState(account.priority);
  const [seenPriority, setSeenPriority] = useState(account.priority);
  if (seenPriority !== account.priority) {
    setSeenPriority(account.priority);
    setLastCommitted(account.priority);
    setValue(String(account.priority));
  }

  const commit = () => {
    const next = Number.parseInt(value, 10);
    if (!Number.isFinite(next) || next < 0 || next === lastCommitted) {
      setValue(String(lastCommitted));
      return;
    }
    setLastCommitted(next);
    onCommit(next);
  };

  return (
    <Input
      aria-label={`Priority for ${account.email || account.name}`}
      type="number"
      min={0}
      value={value}
      disabled={disabled}
      onChange={(event) => setValue(event.target.value)}
      onBlur={commit}
      onKeyDown={(event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          commit();
        }
      }}
      className="h-8 w-24 text-xs"
    />
  );
}

function RoutingPauseButton({
  account,
  pendingPaused,
  disabled,
  onPausedChange,
}: {
  account: ClaudeSidecarRoutingAccount;
  pendingPaused?: boolean;
  disabled: boolean;
  onPausedChange: RoutingProps["onPausedChange"];
}) {
  const paused = pendingPaused ?? account.paused;
  return (
    <Button
      type="button"
      size="sm"
      variant="ghost"
      className={`h-8 gap-1 text-xs ${paused ? "text-emerald-600 hover:text-emerald-700" : "text-amber-600 hover:text-amber-700"}`}
      disabled={disabled || pendingPaused !== undefined}
      aria-label={`${paused ? "Resume" : "Pause"} ${account.email || account.name}`}
      onClick={() => onPausedChange(account.name, !paused)}
    >
      {paused ? <Play className="h-3 w-3" /> : <Pause className="h-3 w-3" />}
      {paused ? "Resume" : "Pause"}
    </Button>
  );
}

function Routing({
  strategy,
  sessionAffinity = null,
  accounts,
  pendingPausedFor,
  busy,
  isLoading = false,
  message,
  onStrategyChange,
  onSessionAffinityChange,
  onPriorityChange,
  onPausedChange,
  onExcludedModelsChange,
}: RoutingProps) {
  return (
    <div className="space-y-3" aria-label="CLIProxyAPI routing controls">
      <SessionAffinityToggle
        checked={sessionAffinity === true}
        enabled={sessionAffinity}
        disabled={busy || isLoading || typeof sessionAffinity !== "boolean"}
        onCheckedChange={onSessionAffinityChange}
      />
      <label className="block space-y-1.5 text-sm font-medium" htmlFor="claude-sidecar-routing-strategy">
        Routing strategy
        <Select
          value={strategy ?? undefined}
          onValueChange={(value) => onStrategyChange(value as ClaudeSidecarRoutingStrategy)}
          disabled={busy || isLoading || !strategy}
        >
          <SelectTrigger id="claude-sidecar-routing-strategy" className="h-9 w-full text-sm sm:max-w-sm">
            <SelectValue placeholder={isLoading ? "Loading routing..." : "Unknown strategy"} />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="round_robin">Round robin</SelectItem>
            <SelectItem value="fill_first">Fill first</SelectItem>
            <SelectItem value="weighted_round_robin">Weighted round robin</SelectItem>
          </SelectContent>
        </Select>
      </label>
      <p className="text-[13px] leading-relaxed text-muted-foreground">
        Fill first burns the highest-priority available account until it cools down. Round robin and weighted round robin mix within the top-priority group; weighted round robin uses each auth file's integer weight (omitted weights default to 1).
      </p>
      {message ? <p className="text-[13px] text-muted-foreground">{message}</p> : null}
      <div className="@container grid gap-2 @3xl:grid-cols-2">
        {isLoading ? <p className="text-xs text-muted-foreground">Loading accounts...</p> : null}
        {!isLoading && accounts.length === 0 ? (
          <p className="text-xs text-muted-foreground">No Claude accounts reported by CLIProxyAPI.</p>
        ) : null}
        {accounts.map((account) => (
          <div
            key={account.name}
            className="space-y-2 rounded-md border bg-card px-3 py-2.5"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="min-w-0">
              <p className={`truncate text-sm font-medium ${account.paused ? "text-muted-foreground line-through" : ""}`}>
                {account.email || account.name}
              </p>
              <p className="truncate font-mono text-xs text-muted-foreground">
                {account.name}
                {(pendingPausedFor?.(account.name) ?? account.paused) ? " | paused" : ""}
              </p>
            </div>
            <div className="flex items-center gap-1.5">
              <PriorityInput
                account={account}
                disabled={busy || isLoading}
                onCommit={(priority) => onPriorityChange(account.name, priority)}
              />
              <RoutingPauseButton
                account={account}
                pendingPaused={pendingPausedFor?.(account.name)}
                disabled={busy || isLoading}
                onPausedChange={onPausedChange}
              />
            </div>
            </div>
            <ExcludedModelsEditor
              name={account.name}
              emailLabel={account.email || account.name}
              excludedModels={account.excludedModels}
              state={account.excludedModelsState}
              disabled={busy || isLoading}
              onChange={(next) => onExcludedModelsChange(account.name, next)}
            />
          </div>
        ))}
      </div>
    </div>
  );
}

function Status() {
  const { state } = useSidecarIntegration();
  if (!state.saveError) {
    return null;
  }
  return <AlertMessage variant="error">{state.saveError}</AlertMessage>;
}

// The parts are consumed as a namespace - `import * as SidecarIntegrationCard`,
// then `<SidecarIntegrationCard.Provider>` - rather than through an exported
// object literal, so this module exports only components (and types) and
// keeps Fast Refresh (`react-refresh/only-export-components`).
export {
  SidecarIntegrationCardProvider as Provider,
  Frame,
  Header,
  Callout,
  Fields,
  Panel,
  BaseUrl,
  Secrets,
  Prefixes,
  FullModels,
  DiscoveredModels,
  Timeouts,
  ReasoningEffort,
  Routing,
  Status,
};
