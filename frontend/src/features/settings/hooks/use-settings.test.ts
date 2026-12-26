import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { render, renderHook, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { createElement, type PropsWithChildren } from "react";
import { toast } from "sonner";
import { describe, expect, it, vi } from "vitest";

import * as settingsApi from "@/features/settings/api";
import { ExcludedModelsEditor } from "@/features/settings/components/excluded-models-editor";
import {
  useClaudeSidecarAccountExcludedModels,
  useClaudeSidecarAccountPause,
  useCliproxyCredentials,
  useSettings,
  useTelemetryConsent,
  useTelemetryPreview,
} from "@/features/settings/hooks/use-settings";
import { ApiError } from "@/lib/api-client";
import { createAccountSummary, createDashboardOverview, createDashboardSettings } from "@/test/mocks/factories";
import { SidecarAuthAccountSchema } from "@/features/accounts/schemas";
import { ClaudeSidecarQuotaResponseSchema, ClaudeSidecarRoutingResponseSchema } from "@/features/settings/schemas";
import { server } from "@/test/mocks/server";

function createTestQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        gcTime: 0,
      },
    },
  });
}

function createWrapper(queryClient: QueryClient) {
  return function Wrapper({ children }: PropsWithChildren) {
    return createElement(QueryClientProvider, { client: queryClient }, children);
  };
}

describe("useClaudeSidecarAccountPause", () => {
  it("keeps the saved pause visible in Settings while routing revalidation is pending", async () => {
    const queryClient = createTestQueryClient();
    const routingKey = ["settings", "claude-sidecar", "routing"];
    const routing = ClaudeSidecarRoutingResponseSchema.parse({ status: "healthy", accounts: [
      { name: "target", paused: false, priority: 5 },
      { name: "other", paused: false, priority: 10 },
    ] });
    queryClient.setQueryData(routingKey, routing);
    let finishRead!: () => void;
    const pendingRead = new Promise<void>((resolve) => { finishRead = resolve; });
    server.use(
      http.put("*/api/claude-sidecar/routing/paused", () => HttpResponse.json({ status: "healthy" })),
      http.get("*/api/claude-sidecar/routing", async () => {
        await pendingRead;
        return new HttpResponse(null, { status: 503 });
      }),
    );
    const { result } = renderHook(() => ({
      routing: useQuery({ queryKey: routingKey, queryFn: settingsApi.getClaudeSidecarRouting, staleTime: Infinity }),
      pause: useClaudeSidecarAccountPause(),
    }), { wrapper: createWrapper(queryClient) });

    try {
      await result.current.pause.mutateAsync({ name: "target", paused: true });
      await waitFor(() => {
        expect(result.current.pause.pendingPausedFor("target")).toBeUndefined();
        expect(result.current.routing.isFetching).toBe(true);
        expect(result.current.routing.data?.accounts).toEqual([{ ...routing.accounts[0], paused: true }, routing.accounts[1]]);
      });
    } finally {
      finishRead();
    }
    await waitFor(() => expect(result.current.routing.isError).toBe(true));
    expect(result.current.routing.data?.accounts[0].paused).toBe(true);
  });

  it("refreshes the credential inventory after a pause", async () => {
    const queryClient = createTestQueryClient();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useClaudeSidecarAccountPause(), {
      wrapper: createWrapper(queryClient),
    });

    await result.current.mutateAsync({ name: "claude-a@example.com.json", paused: true });

    await waitFor(() => {
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["settings", "cliproxy-accounts"] });
    });
  });
});

describe("useCliproxyCredentials", () => {
  it("polls the inventory while the panel is enabled", () => {
    const queryClient = createTestQueryClient();
    renderHook(() => useCliproxyCredentials(true), {
      wrapper: createWrapper(queryClient),
    });

    const query = queryClient.getQueryCache().find({ queryKey: ["settings", "cliproxy-accounts"] });
    expect(query?.options.refetchInterval).toBe(60_000);
  });
});

describe("useSettings", () => {
  it("loads settings and invalidates cache on update", async () => {
    const queryClient = createTestQueryClient();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    const { result } = renderHook(() => useSettings(), {
      wrapper: createWrapper(queryClient),
    });

    await waitFor(() => expect(result.current.settingsQuery.isSuccess).toBe(true));
    expect(result.current.settingsQuery.data?.stickyThreadsEnabled).toBeTypeOf("boolean");
    expect(result.current.settingsQuery.data?.openaiCacheAffinityMaxAgeSeconds).toBeTypeOf("number");
    expect(result.current.settingsQuery.data?.dashboardSessionTtlSeconds).toBeTypeOf("number");

    await result.current.updateSettingsMutation.mutateAsync({
      stickyThreadsEnabled: false,
      preferEarlierResetAccounts: true,
      preferEarlierResetWindow: "secondary",
      openaiCacheAffinityMaxAgeSeconds: 180,
      dashboardSessionTtlSeconds: 31536000,
      stickyReallocationBudgetThresholdPct: 95,
      stickyReallocationPrimaryBudgetThresholdPct: 95,
      stickyReallocationSecondaryBudgetThresholdPct: 100,
      importWithoutOverwrite: true,
      totpRequiredOnLogin: false,
      apiKeyAuthEnabled: true,
    });

    await waitFor(() => {
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["settings", "detail"] });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["settings", "cliproxy-accounts"] });
    });
  });

  it("retries once on settings_conflict without toasting the conflict", async () => {
    const queryClient = createTestQueryClient();
    const loaded = createDashboardSettings({ version: 3, stickyThreadsEnabled: false });
    const afterConflict = createDashboardSettings({ version: 4, stickyThreadsEnabled: false });
    const saved = createDashboardSettings({ version: 5, stickyThreadsEnabled: true });
    server.use(http.get("*/api/settings", () => HttpResponse.json(loaded)));

    const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");
    const toastSuccess = vi.spyOn(toast, "success").mockImplementation(() => "");
    const updateSpy = vi
      .spyOn(settingsApi, "updateSettings")
      .mockRejectedValueOnce(
        new ApiError({
          message: "Settings were modified since this form was loaded; reload and retry",
          status: 409,
          code: "settings_conflict",
        }),
      )
      .mockResolvedValueOnce(saved);
    const getSpy = vi.spyOn(settingsApi, "getSettings");

    try {
      const { result } = renderHook(() => useSettings(), {
        wrapper: createWrapper(queryClient),
      });

      await waitFor(() => expect(result.current.settingsQuery.isSuccess).toBe(true));
      expect(result.current.settingsQuery.data?.version).toBe(3);
      getSpy.mockResolvedValueOnce(afterConflict);

      await result.current.updateSettingsMutation.mutateAsync({ stickyThreadsEnabled: true });

      expect(updateSpy).toHaveBeenCalledTimes(2);
      expect(updateSpy).toHaveBeenNthCalledWith(1, {
        stickyThreadsEnabled: true,
        expectedVersion: 3,
      });
      expect(updateSpy).toHaveBeenNthCalledWith(2, {
        stickyThreadsEnabled: true,
        expectedVersion: 4,
      });
      expect(toastError).not.toHaveBeenCalled();
      expect(toastSuccess).toHaveBeenCalled();
    } finally {
      updateSpy.mockRestore();
      getSpy.mockRestore();
      toastError.mockRestore();
      toastSuccess.mockRestore();
    }
  });

  it("retries a one-flag dashboard layout patch without expanding the stale snapshot", async () => {
    const queryClient = createTestQueryClient();
    const loaded = createDashboardSettings({
      version: 3,
      dashboardLayout: {
        requests: true,
        tokens: true,
        estimatedCost: true,
        conversations: false,
        errorRate: true,
        usage: true,
        accounts: true,
        requestLogs: false,
      },
    });
    const afterConflict = createDashboardSettings({ version: 4, dashboardLayout: loaded.dashboardLayout });
    const saved = createDashboardSettings({
      version: 5,
      dashboardLayout: { ...loaded.dashboardLayout, conversations: true },
    });
    server.use(http.get("*/api/settings", () => HttpResponse.json(loaded)));

    const updateSpy = vi
      .spyOn(settingsApi, "updateSettings")
      .mockRejectedValueOnce(
        new ApiError({
          message: "Settings were modified since this form was loaded; reload and retry",
          status: 409,
          code: "settings_conflict",
        }),
      )
      .mockResolvedValueOnce(saved);
    const getSpy = vi.spyOn(settingsApi, "getSettings");

    try {
      const { result } = renderHook(() => useSettings(), {
        wrapper: createWrapper(queryClient),
      });

      await waitFor(() => expect(result.current.settingsQuery.isSuccess).toBe(true));
      getSpy.mockResolvedValueOnce(afterConflict);

      await result.current.updateSettingsMutation.mutateAsync({
        dashboardLayout: { conversations: true },
      });

      expect(updateSpy).toHaveBeenCalledTimes(2);
      expect(updateSpy).toHaveBeenNthCalledWith(1, {
        dashboardLayout: { conversations: true },
        expectedVersion: 3,
      });
      expect(updateSpy).toHaveBeenNthCalledWith(2, {
        dashboardLayout: { conversations: true },
        expectedVersion: 4,
      });
    } finally {
      updateSpy.mockRestore();
      getSpy.mockRestore();
    }
  });

  it("fetches settings before PUT when the query cache is cold", async () => {
    const queryClient = createTestQueryClient();
    const loaded = createDashboardSettings({ version: 3, stickyThreadsEnabled: false });
    const cold = createDashboardSettings({ version: 9, stickyThreadsEnabled: false });
    const saved = createDashboardSettings({ version: 10, stickyThreadsEnabled: true });
    server.use(http.get("*/api/settings", () => HttpResponse.json(loaded)));

    const updateSpy = vi.spyOn(settingsApi, "updateSettings").mockResolvedValue(saved);
    const getSpy = vi.spyOn(settingsApi, "getSettings");

    try {
      const { result } = renderHook(() => useSettings(), {
        wrapper: createWrapper(queryClient),
      });

      await waitFor(() => expect(result.current.settingsQuery.isSuccess).toBe(true));
      queryClient.removeQueries({ queryKey: ["settings", "detail"] });
      getSpy.mockResolvedValue(cold);

      await result.current.updateSettingsMutation.mutateAsync({ stickyThreadsEnabled: true });

      expect(updateSpy).toHaveBeenCalledWith({
        stickyThreadsEnabled: true,
        expectedVersion: 9,
      });
    } finally {
      updateSpy.mockRestore();
      getSpy.mockRestore();
    }
  });

  it("does not retry collection patches after settings_conflict", async () => {
    const queryClient = createTestQueryClient();
    const loaded = createDashboardSettings({ version: 3 });
    const afterConflict = createDashboardSettings({ version: 4, modelAliases: { other: { targets: ["gpt-5.4"] } } });
    server.use(http.get("*/api/settings", () => HttpResponse.json(loaded)));

    const conflict = new ApiError({
      message: "Settings were modified by another writer; reload and retry",
      status: 409,
      code: "settings_conflict",
    });
    const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");
    const toastSuccess = vi.spyOn(toast, "success").mockImplementation(() => "");
    const updateSpy = vi.spyOn(settingsApi, "updateSettings").mockRejectedValueOnce(conflict);
    const getSpy = vi.spyOn(settingsApi, "getSettings");

    try {
      const { result } = renderHook(() => useSettings(), {
        wrapper: createWrapper(queryClient),
      });

      await waitFor(() => expect(result.current.settingsQuery.isSuccess).toBe(true));
      getSpy.mockResolvedValueOnce(afterConflict);

      await expect(
        result.current.updateSettingsMutation.mutateAsync({
          modelAliases: { north: { targets: ["gpt-5.4"] } },
        }),
      ).rejects.toMatchObject({ code: "settings_conflict" });

      expect(updateSpy).toHaveBeenCalledTimes(1);
      expect(toastError).toHaveBeenCalled();
      expect(toastSuccess).not.toHaveBeenCalled();
    } finally {
      updateSpy.mockRestore();
      getSpy.mockRestore();
      toastError.mockRestore();
      toastSuccess.mockRestore();
    }
  });

  it("does not retry weeklyPaceWorkingDays after settings_conflict", async () => {
    const queryClient = createTestQueryClient();
    const loaded = createDashboardSettings({ version: 3 });
    server.use(http.get("*/api/settings", () => HttpResponse.json(loaded)));

    const conflict = new ApiError({
      message: "Settings were modified by another writer; reload and retry",
      status: 409,
      code: "settings_conflict",
    });
    const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");
    const updateSpy = vi.spyOn(settingsApi, "updateSettings").mockRejectedValueOnce(conflict);
    const getSpy = vi.spyOn(settingsApi, "getSettings");

    try {
      const { result } = renderHook(() => useSettings(), {
        wrapper: createWrapper(queryClient),
      });

      await waitFor(() => expect(result.current.settingsQuery.isSuccess).toBe(true));
      getSpy.mockResolvedValueOnce(createDashboardSettings({ version: 4 }));

      await expect(
        result.current.updateSettingsMutation.mutateAsync({
          weeklyPaceWorkingDays: "0,1,2,3,4",
        }),
      ).rejects.toMatchObject({ code: "settings_conflict" });

      expect(updateSpy).toHaveBeenCalledTimes(1);
      expect(toastError).toHaveBeenCalled();
    } finally {
      updateSpy.mockRestore();
      getSpy.mockRestore();
      toastError.mockRestore();
    }
  });

  it("rejects a collection patch built against a stale expectedVersion", async () => {
    const queryClient = createTestQueryClient();
    const loaded = createDashboardSettings({ version: 3, stickyThreadsEnabled: false });
    server.use(http.get("*/api/settings", () => HttpResponse.json(loaded)));

    const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");
    const updateSpy = vi.spyOn(settingsApi, "updateSettings");

    try {
      const { result } = renderHook(() => useSettings(), {
        wrapper: createWrapper(queryClient),
      });

      await waitFor(() => expect(result.current.settingsQuery.isSuccess).toBe(true));
      queryClient.setQueryData(["settings", "detail"], {
        ...result.current.settingsQuery.data!,
        version: 4,
      });

      await expect(
        result.current.updateSettingsMutation.mutateAsync({
          modelAliases: { north: { targets: ["gpt-5.4"] } },
          expectedVersion: 3,
        }),
      ).rejects.toMatchObject({ code: "settings_conflict" });

      expect(updateSpy).not.toHaveBeenCalled();
      expect(toastError).toHaveBeenCalled();
    } finally {
      updateSpy.mockRestore();
      toastError.mockRestore();
    }
  });

  it("sends a queued collection patch after this client's own save", async () => {
    const queryClient = createTestQueryClient();
    const loaded = createDashboardSettings({ version: 3, stickyThreadsEnabled: false });
    const afterOwnSave = createDashboardSettings({ version: 4, stickyThreadsEnabled: true });
    const afterCollection = createDashboardSettings({
      version: 5,
      stickyThreadsEnabled: true,
      modelAliases: { north: { targets: ["gpt-5.4"] } },
    });
    server.use(http.get("*/api/settings", () => HttpResponse.json(loaded)));

    const updateSpy = vi
      .spyOn(settingsApi, "updateSettings")
      .mockResolvedValueOnce(afterOwnSave)
      .mockResolvedValueOnce(afterCollection);

    try {
      const { result } = renderHook(() => useSettings(), {
        wrapper: createWrapper(queryClient),
      });

      await waitFor(() => expect(result.current.settingsQuery.isSuccess).toBe(true));
      await result.current.updateSettingsMutation.mutateAsync({ stickyThreadsEnabled: true });
      queryClient.setQueryData(["settings", "detail"], afterOwnSave);

      await result.current.updateSettingsMutation.mutateAsync({
        modelAliases: { north: { targets: ["gpt-5.4"] } },
        expectedVersion: 3,
      });

      expect(updateSpy).toHaveBeenCalledTimes(2);
      expect(updateSpy).toHaveBeenNthCalledWith(2, {
        modelAliases: { north: { targets: ["gpt-5.4"] } },
        expectedVersion: 4,
      });
    } finally {
      updateSpy.mockRestore();
    }
  });

  it("rejects a queued overlapping collection patch after this client's collection save", async () => {
    const queryClient = createTestQueryClient();
    const loaded = createDashboardSettings({ version: 3, modelAliases: { north: { targets: ["gpt-5.4"] } } });
    const afterFirst = createDashboardSettings({ version: 4, modelAliases: { north: { targets: ["gpt-5.4"] } } });
    server.use(http.get("*/api/settings", () => HttpResponse.json(loaded)));

    const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");
    const updateSpy = vi.spyOn(settingsApi, "updateSettings").mockResolvedValueOnce(afterFirst);

    try {
      const { result } = renderHook(() => useSettings(), {
        wrapper: createWrapper(queryClient),
      });

      await waitFor(() => expect(result.current.settingsQuery.isSuccess).toBe(true));
      await result.current.updateSettingsMutation.mutateAsync({
        modelAliases: { north: { targets: ["gpt-5.4"] } },
        expectedVersion: 3,
      });
      queryClient.setQueryData(["settings", "detail"], afterFirst);

      await expect(
        result.current.updateSettingsMutation.mutateAsync({
          modelAliases: { south: { targets: ["gpt-5.4"] } },
          expectedVersion: 3,
        }),
      ).rejects.toMatchObject({ code: "settings_conflict" });

      expect(updateSpy).toHaveBeenCalledTimes(1);
      expect(toastError).toHaveBeenCalled();
    } finally {
      updateSpy.mockRestore();
      toastError.mockRestore();
    }
  });
});

describe("useClaudeSidecarAccountExcludedModels", () => {
  it.each((["routing", "quota", "accounts", "dashboard"] as const).flatMap((surface) =>
    (["healthy", "confirmed", "unknown", "transport"] as const).map((outcome) => ({ surface, outcome })),
  ))(
    "preserves exclusions after failed $surface refresh with $outcome write outcome",
    async ({ surface, outcome }) => {
      const queryClient = createTestQueryClient();
      const user = userEvent.setup();
      const name = "claude-a@example.com.json";
      const auth = SidecarAuthAccountSchema.parse({ name, excludedModelsState: "available" });
      const other = SidecarAuthAccountSchema.parse({ name: "other.json", excludedModels: ["keep-*"], excludedModelsState: "available" });
      const account = createAccountSummary({ sidecarAuths: [auth, other] });
      const routing = ClaudeSidecarRoutingResponseSchema.parse({ status: "healthy", accounts: [auth, other] });
      const quota = ClaudeSidecarQuotaResponseSchema.parse({ status: "healthy", accounts: [auth, other] });
      const accounts = { accounts: [account] };
      const dashboard = createDashboardOverview({ accounts: [account] });
      const queryKey = surface === "accounts" ? ["accounts", "list"]
        : surface === "dashboard" ? ["dashboard", "overview", "24h"]
        : ["settings", "claude-sidecar", surface];
      const initialData = surface === "routing" ? routing : surface === "quota" ? quota
        : surface === "accounts" ? accounts : dashboard;
      const payloads: unknown[] = [];
      let failedReads = 0;
      server.use(
        http.get("*/api/test-exclusions", () => {
          failedReads += 1;
          return new HttpResponse(null, { status: 500 });
        }),
        http.put("*/api/claude-sidecar/routing/excluded-models", async ({ request }) => {
          const body = await request.json() as { name: string; excludedModels: string[] };
          payloads.push(body);
          if (outcome === "transport") return HttpResponse.error();
          return HttpResponse.json(outcome === "healthy"
            ? { ...routing, accounts: [{ ...auth, excludedModels: body.excludedModels }, other] }
            : { status: "unreachable", accounts: [], savedAccount: outcome === "confirmed"
              ? { ...auth, excludedModels: body.excludedModels } : null });
        }),
      );
      function Editor() {
        const query = useQuery({
          queryKey,
          initialData,
          staleTime: Infinity,
          queryFn: async () => {
            const response = await fetch("/api/test-exclusions");
            if (!response.ok) throw new Error("Refresh failed");
            return initialData;
          },
        });
        const mutation = useClaudeSidecarAccountExcludedModels();
        const first = query.data.accounts[0];
        const row = "sidecarAuths" in first ? first.sidecarAuths[0] : first;
        return createElement(ExcludedModelsEditor, {
          name,
          emailLabel: "a@example.com",
          excludedModels: row.excludedModels,
          state: row.excludedModelsState,
          disabled: mutation.isPending,
          onChange: (excludedModels: string[]) => mutation.mutate({ name, excludedModels }),
        });
      }
      render(createElement(Editor), { wrapper: createWrapper(queryClient) });
      const fable = screen.getByRole("switch", { name: "Exclude Fable on a@example.com" });
      const haiku = screen.getByRole("switch", { name: "Exclude Haiku on a@example.com" });
      await user.click(fable);
      await waitFor(() => expect(failedReads).toBe(1));
      if (outcome === "unknown" || outcome === "transport") {
        await waitFor(() => expect(screen.getByRole("alert")).toBeInTheDocument());
        expect(haiku).toBeDisabled();
        await user.click(haiku);
        expect(payloads).toEqual([{ name, excludedModels: ["claude-fable-*"] }]);
        return;
      }
      await waitFor(() => expect(haiku).toBeEnabled());
      expect(fable).toBeChecked();
      await user.click(haiku);
      await waitFor(() => expect(payloads).toEqual([
        { name, excludedModels: ["claude-fable-*"] },
        { name, excludedModels: ["claude-fable-*", "claude-haiku-*"] },
      ]));
      await waitFor(() => expect(failedReads).toBe(2));
      await waitFor(() => expect(haiku).toBeEnabled());
      const cached = queryClient.getQueryData<typeof initialData>(queryKey)!;
      const first = cached.accounts[0];
      expect("sidecarAuths" in first ? first.sidecarAuths[1] : cached.accounts[1]).toEqual(
        expect.objectContaining({ name: "other.json", excludedModels: ["keep-*"], excludedModelsState: "available" }),
      );
    },
  );

  it.each([
    ["dashboard", "overview", "24h"],
    ["accounts", "list"],
    ["settings", "claude-sidecar", "routing"],
    ["settings", "claude-sidecar", "quota"],
  ])("preserves successive edits while refreshing %s", async (...queryKey) => {
    const queryClient = createTestQueryClient();
    const user = userEvent.setup();
    const name = "claude-a@example.com.json";
    const payloads: unknown[] = [];
    let stored: string[] = [];
    let releaseRefresh!: () => void;
    const refreshGate = new Promise<void>((resolve) => { releaseRefresh = resolve; });
    let refreshStarted = false;

    server.use(
      http.put("*/api/claude-sidecar/routing/excluded-models", async ({ request }) => {
        const body = await request.json() as { name: string; excludedModels: string[] };
        payloads.push(body);
        stored = body.excludedModels;
        return HttpResponse.json({ status: "healthy", message: null, strategy: null, accounts: [] });
      }),
    );

    function Editor() {
      const query = useQuery({
        queryKey,
        queryFn: async () => {
          if (payloads.length === 1) {
            refreshStarted = true;
            await refreshGate;
          }
          const row = SidecarAuthAccountSchema.parse({ name, excludedModels: [...stored], excludedModelsState: "available" });
          return queryKey[0] === "settings"
            ? { accounts: [row] }
            : { accounts: [createAccountSummary({ sidecarAuths: [row] })] };
        },
      });
      const mutation = useClaudeSidecarAccountExcludedModels();
      if (!query.data) return null;
      return createElement(ExcludedModelsEditor, {
        name,
        emailLabel: "a@example.com",
        excludedModels: "sidecarAuths" in query.data.accounts[0]
          ? query.data.accounts[0].sidecarAuths[0].excludedModels : query.data.accounts[0].excludedModels,
        disabled: mutation.isPending,
        onChange: (excludedModels: string[]) => mutation.mutate({ name, excludedModels }),
      });
    }

    render(createElement(Editor), { wrapper: createWrapper(queryClient) });
    try {
      const fable = await screen.findByRole("switch", { name: "Exclude Fable on a@example.com" });
      const haiku = screen.getByRole("switch", { name: "Exclude Haiku on a@example.com" });
      await user.click(fable);
      await waitFor(() => expect(refreshStarted).toBe(true));
      await user.click(haiku);
      expect(haiku).toBeDisabled();
      expect(payloads).toEqual([{ name, excludedModels: ["claude-fable-*"] }]);

      releaseRefresh();
      await waitFor(() => expect(haiku).toBeEnabled());
      expect(fable).toBeChecked();
      await user.click(haiku);
      await waitFor(() => expect(payloads).toEqual([
        { name, excludedModels: ["claude-fable-*"] },
        { name, excludedModels: ["claude-fable-*", "claude-haiku-*"] },
      ]));
      await waitFor(() => expect(haiku).toBeEnabled());
      expect(haiku).toBeChecked();
    } finally {
      releaseRefresh();
    }
  });

  it("toasts when the endpoint answers 200 with a non-healthy status", async () => {
    const queryClient = createTestQueryClient();
    const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");
    server.use(
      http.put("*/api/claude-sidecar/routing/excluded-models", () =>
        HttpResponse.json({
          status: "not_configured",
          message: "Claude sidecar management key is not configured",
          strategy: null,
          accounts: [],
        }),
      ),
    );

    try {
      const { result } = renderHook(() => useClaudeSidecarAccountExcludedModels(), {
        wrapper: createWrapper(queryClient),
      });

      await result.current.mutateAsync({
        name: "claude-a@example.com.json",
        excludedModels: ["claude-fable-*"],
      });

      await waitFor(() =>
        expect(toastError).toHaveBeenCalledWith(
          "Claude sidecar management key is not configured",
        ),
      );
    } finally {
      toastError.mockRestore();
    }
  });

  it("does not toast on a healthy response", async () => {
    const queryClient = createTestQueryClient();
    const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");

    try {
      const { result } = renderHook(() => useClaudeSidecarAccountExcludedModels(), {
        wrapper: createWrapper(queryClient),
      });

      await result.current.mutateAsync({
        name: "claude-a@example.com.json",
        excludedModels: ["claude-fable-*"],
      });

      expect(toastError).not.toHaveBeenCalled();
    } finally {
      toastError.mockRestore();
    }
  });
});

describe("useTelemetryConsent", () => {
  it("loads consent and invalidates cache on decision", async () => {
    const queryClient = createTestQueryClient();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    const { result } = renderHook(() => useTelemetryConsent(), {
      wrapper: createWrapper(queryClient),
    });

    await waitFor(() => expect(result.current.telemetryConsentQuery.isSuccess).toBe(true));
    expect(result.current.telemetryConsentQuery.data?.state).toBe("enabled");
    expect(result.current.telemetryConsentQuery.data?.active).toBe(true);
    // A persisted decision skips the expensive snapshot build entirely.
    expect(result.current.telemetryConsentQuery.data?.preview).toBeNull();

    await result.current.updateTelemetryConsentMutation.mutateAsync({ enabled: false });

    await waitFor(() => {
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["settings", "telemetry"] });
    });
  });
});

describe("useTelemetryPreview", () => {
  it("stays idle until enabled, then loads the preview envelope", async () => {
    const queryClient = createTestQueryClient();

    const { result, rerender } = renderHook(({ enabled }) => useTelemetryPreview(enabled), {
      wrapper: createWrapper(queryClient),
      initialProps: { enabled: false },
    });

    expect(result.current.telemetryPreviewQuery.isFetching).toBe(false);
    expect(result.current.telemetryPreviewQuery.data).toBeUndefined();

    rerender({ enabled: true });

    await waitFor(() => expect(result.current.telemetryPreviewQuery.isSuccess).toBe(true));
    const preview = result.current.telemetryPreviewQuery.data?.preview;
    expect(preview?.heartbeat.metrics.schema_version).toBe(2);
    expect(preview?.heartbeat.instance_id).toBe("00000000-0000-4000-8000-000000000000");
    expect(preview?.heartbeat.timestamp).toBe("2026-08-06T00:00:00Z");
    expect(preview?.day.utc_date).toBe("2026-08-05");
  });
});
