import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { HttpResponse, http } from "msw";
import { createElement, type PropsWithChildren } from "react";
import { toast } from "sonner";
import { describe, expect, it, vi } from "vitest";

import {
  useAccounts,
  useAccountMutations,
  useAccountUsageResetCredits,
} from "@/features/accounts/hooks/use-accounts";
import { useDashboard } from "@/features/dashboard/hooks/use-dashboard";
import type { OverviewTimeframe } from "@/features/dashboard/schemas";
import { createAccountSummary, createDashboardOverview } from "@/test/mocks/factories";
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

describe("native account pause state", () => {
  it.each([
    ["pause", "rate_limited", "paused"],
    ["reactivate", "paused", "active"],
  ])("updates every cached view and rolls back a failed %s", async (operation, before, after) => {
    const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } });
    const errorToast = vi.spyOn(toast, "error").mockImplementation(() => "");
    const account = createAccountSummary({ accountId: "target", status: before });
    const sibling = createAccountSummary({ accountId: "sibling", status: "active" });
    const keys = [
      ["accounts", "list"],
      ["dashboard", "overview", "1d"],
      ["dashboard", "overview", "7d"],
    ];
    client.setQueryData(keys[0], { accounts: [account, sibling] });
    for (const key of keys.slice(1)) {
      client.setQueryData(key, createDashboardOverview({ accounts: [account, sibling] }));
    }
    let finish!: () => void;
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    server.use(http.post(`*/api/accounts/target/${operation}`, async () => {
      await pending;
      return HttpResponse.json({ error: { code: "test_failure", message: "Update failed" } }, { status: 409 });
    }));
    const { result } = renderHook(() => useAccountMutations(), { wrapper: createWrapper(client) });
    const expectStatus = (status: string) => {
      for (const key of keys) {
        expect(client.getQueryData(key)).toMatchObject({ accounts: [{ ...account, status }, sibling] });
      }
    };

    try {
      act(() => {
        const mutation = operation === "pause" ? result.current.pauseMutation : result.current.resumeMutation;
        mutation.mutate("target");
      });
      await waitFor(() => expectStatus(after));
      expect(result.current.pendingPauseIds).toEqual(["target"]);
    } finally {
      finish();
    }
    await waitFor(() => expectStatus(before));
    await waitFor(() => expect(result.current.pendingPauseIds).toEqual([]));
    expect(errorToast).toHaveBeenCalledWith("Update failed");
  });

  it.each([true, false])("keeps a placeholder in sync when a pause succeeds=%s", async (succeeds) => {
    const client = createTestQueryClient();
    const account = createAccountSummary({ accountId: "target", status: "active" });
    const overview = createDashboardOverview({ accounts: [account] });
    client.setQueryData(["dashboard", "overview", "7d"], overview);
    let finishWrite!: () => void;
    const pendingWrite = new Promise<void>((resolve) => { finishWrite = resolve; });
    let finishRead!: () => void;
    const pendingRead = new Promise<void>((resolve) => { finishRead = resolve; });
    let status = "active";
    server.use(
      http.post("*/api/accounts/target/pause", async () => {
        await pendingWrite;
        if (!succeeds) return HttpResponse.json({ error: { message: "Pause failed" } }, { status: 409 });
        status = "paused";
        return HttpResponse.json({ status });
      }),
      http.get("*/api/dashboard/overview", async ({ request }) => {
        if (new URL(request.url).searchParams.get("timeframe") === "1d") await pendingRead;
        return HttpResponse.json({ ...overview, accounts: [{ ...account, status }] });
      }),
    );
    const { result, rerender } = renderHook(({ timeframe }: { timeframe: OverviewTimeframe }) => ({
      overview: useDashboard(timeframe),
      ...useAccountMutations(),
    }), { initialProps: { timeframe: "7d" }, wrapper: createWrapper(client) });

    try {
      rerender({ timeframe: "1d" });
      expect(result.current.overview.isPlaceholderData).toBe(true);
      expect(result.current.overview.data?.accounts[0].status).toBe("active");
      act(() => { result.current.pauseMutation.mutate("target"); });
      await waitFor(() => expect(result.current.overview.data?.accounts[0].status).toBe("paused"));
      finishWrite();
      await waitFor(() => expect(result.current.pauseMutation.status).toBe(succeeds ? "success" : "error"));
      expect(result.current.overview.isPlaceholderData).toBe(true);
      expect(result.current.overview.data).toEqual({ ...overview, accounts: [{ ...account, status }] });
    } finally {
      finishWrite();
      finishRead();
    }
    await waitFor(() => expect(result.current.overview.isPlaceholderData).toBe(false));
  });

  it("replaces an uncached timeframe read started before Resume completed", async () => {
    const client = createTestQueryClient();
    const account = createAccountSummary({ accountId: "target", status: "paused" });
    const overview = createDashboardOverview({ accounts: [account] });
    client.setQueryData(["dashboard", "overview", "7d"], overview);
    let finishWrite!: () => void;
    const pendingWrite = new Promise<void>((resolve) => { finishWrite = resolve; });
    let finishFirstRead!: () => void;
    const pendingFirstRead = new Promise<void>((resolve) => { finishFirstRead = resolve; });
    let reads = 0;
    let status = "paused";
    server.use(
      http.post("*/api/accounts/target/reactivate", async () => {
        await pendingWrite;
        status = "active";
        return HttpResponse.json({ status: "active" });
      }),
      http.get("*/api/dashboard/overview", async ({ request }) => {
        const result = { ...overview, accounts: [{ ...account, status }] };
        if (new URL(request.url).searchParams.get("timeframe") === "1d" && ++reads === 1) {
          await pendingFirstRead;
        }
        return HttpResponse.json(result);
      }),
    );
    const { result, rerender } = renderHook(({ timeframe }: { timeframe: OverviewTimeframe }) => ({
      overview: useDashboard(timeframe),
      ...useAccountMutations(),
    }), { initialProps: { timeframe: "7d" }, wrapper: createWrapper(client) });

    try {
      act(() => { result.current.resumeMutation.mutate("target"); });
      await waitFor(() => expect(result.current.overview.data?.accounts[0].status).toBe("active"));
      rerender({ timeframe: "1d" });
      await waitFor(() => expect(reads).toBe(1));
      expect(client.getQueryData(["dashboard", "overview", "1d"])).toBeUndefined();
      finishWrite();
      await waitFor(() => expect(result.current.resumeMutation.isSuccess).toBe(true));
      finishFirstRead();
      await waitFor(() => {
        expect(result.current.overview.isPlaceholderData).toBe(false);
        expect(result.current.overview.data?.accounts[0].status).toBe("active");
        expect(reads).toBe(2);
      });
    } finally {
      finishWrite();
      finishFirstRead();
    }
  });
});

describe("useAccounts", () => {
  it("loads accounts and invalidates related queries after mutations", async () => {
    const queryClient = createTestQueryClient();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    let usageResetBody: unknown;
    server.use(
      http.post("/api/accounts/:accountId/usage-reset-credits/consume", async ({ params, request }) => {
        const accountId = String(params.accountId);
        usageResetBody = await request.json();
        return HttpResponse.json({
          status: "reset",
          accountId,
          code: "reset",
          windowsReset: 2,
          usageWritten: true,
          primaryUsedPercentBefore: 99,
          primaryUsedPercentAfter: 1,
          secondaryUsedPercentBefore: 80,
          secondaryUsedPercentAfter: 1,
          accountStatusBefore: "rate_limited",
          accountStatusAfter: "active",
        });
      }),
    );
    const { result } = renderHook(() => useAccounts(), {
      wrapper: createWrapper(queryClient),
    });

    await waitFor(() => expect(result.current.accountsQuery.isSuccess).toBe(true));
    const firstAccountId = result.current.accountsQuery.data?.[0]?.accountId;
    expect(firstAccountId).toBeTruthy();

    await result.current.pauseMutation.mutateAsync(firstAccountId as string);
    await result.current.resumeMutation.mutateAsync(firstAccountId as string);
    await result.current.probeMutation.mutateAsync({
      accountId: firstAccountId as string,
    });
    await result.current.usageResetMutation.mutateAsync({
      accountId: firstAccountId as string,
    });
    expect(usageResetBody).toEqual({
      redeemRequestId: expect.any(String),
    });
    const routingPolicyResult = await result.current.routingPolicyMutation.mutateAsync({
      accountId: firstAccountId as string,
      routingPolicy: "preserve",
    });
    expect(routingPolicyResult.routingPolicy).toBe("preserve");

    const imported = await result.current.importMutation.mutateAsync(
      new File(["{}"], "auth.json", { type: "application/json" }),
    );
    await result.current.deleteMutation.mutateAsync({ accountId: imported.accountId, deleteHistory: false });

    await waitFor(() => {
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["accounts", "list"] });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["accounts", "trends"] });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["accounts", "usage-reset-credits"] });
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: ["accounts", "trends", firstAccountId],
      });
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: ["accounts", "usage-reset-credits", firstAccountId],
      });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["dashboard", "overview"] });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["dashboard", "projections"] });
    });
  });

  it("exports auth for an account without invalidating account queries", async () => {
    const queryClient = createTestQueryClient();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    const { result } = renderHook(() => useAccounts(), {
      wrapper: createWrapper(queryClient),
    });

    await waitFor(() => expect(result.current.accountsQuery.isSuccess).toBe(true));
    const firstAccountId = result.current.accountsQuery.data?.[0]?.accountId;
    expect(firstAccountId).toBeTruthy();

    await result.current.exportAuthMutation.mutateAsync(firstAccountId as string);

    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: ["accounts", "list"] });
    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: ["accounts", "trends"] });
    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: ["accounts", "usage-reset-credits"] });
    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: ["dashboard", "overview"] });
    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: ["dashboard", "projections"] });
  });

  it("reuses the dashboard usage reset redemption id after a failed attempt", async () => {
    const queryClient = createTestQueryClient();
    const usageResetBodies: unknown[] = [];
    server.use(
      http.post("/api/accounts/:accountId/usage-reset-credits/consume", async ({ params, request }) => {
        const accountId = String(params.accountId);
        usageResetBodies.push(await request.json());
        if (usageResetBodies.length === 1) {
          return HttpResponse.json(
            {
              error: {
                code: "upstream_timeout",
                message: "Upstream response was lost",
              },
            },
            { status: 504 },
          );
        }
        return HttpResponse.json({
          status: "already_redeemed",
          accountId,
          code: "already_redeemed",
          windowsReset: 1,
          usageWritten: true,
          primaryUsedPercentBefore: 99,
          primaryUsedPercentAfter: 1,
          secondaryUsedPercentBefore: 80,
          secondaryUsedPercentAfter: 1,
          accountStatusBefore: "rate_limited",
          accountStatusAfter: "active",
        });
      }),
    );
    const { result } = renderHook(() => useAccounts(), {
      wrapper: createWrapper(queryClient),
    });

    await waitFor(() => expect(result.current.accountsQuery.isSuccess).toBe(true));

    await expect(
      result.current.usageResetMutation.mutateAsync({ accountId: "acc_primary" }),
    ).rejects.toThrow("Upstream response was lost");
    await result.current.usageResetMutation.mutateAsync({ accountId: "acc_primary" });

    expect(usageResetBodies).toHaveLength(2);
    expect(usageResetBodies[0]).toEqual({
      redeemRequestId: expect.any(String),
    });
    expect(usageResetBodies[1]).toEqual(usageResetBodies[0]);
  });

  it("does not reuse a failed dashboard usage reset redemption id for another account", async () => {
    const queryClient = createTestQueryClient();
    const usageResetBodies: unknown[] = [];
    server.use(
      http.post("/api/accounts/:accountId/usage-reset-credits/consume", async ({ request }) => {
        usageResetBodies.push(await request.json());
        return HttpResponse.json(
          {
            error: {
              code: "upstream_timeout",
              message: "Upstream response was lost",
            },
          },
          { status: 504 },
        );
      }),
    );
    const { result } = renderHook(() => useAccounts(), {
      wrapper: createWrapper(queryClient),
    });

    await waitFor(() => expect(result.current.accountsQuery.isSuccess).toBe(true));

    await expect(
      result.current.usageResetMutation.mutateAsync({ accountId: "acc_primary" }),
    ).rejects.toThrow("Upstream response was lost");
    await expect(
      result.current.usageResetMutation.mutateAsync({ accountId: "acc_secondary" }),
    ).rejects.toThrow("Upstream response was lost");

    expect(usageResetBodies).toHaveLength(2);
    expect(usageResetBodies[0]).toEqual({
      redeemRequestId: expect.any(String),
    });
    expect(usageResetBodies[1]).toEqual({
      redeemRequestId: expect.any(String),
    });
    expect(usageResetBodies[1]).not.toEqual(usageResetBodies[0]);
  });

  it("does not permanently poll usage reset credits", async () => {
    const queryClient = createTestQueryClient();
    const accountId = "acc_primary";

    const { result } = renderHook(() => useAccountUsageResetCredits(accountId), {
      wrapper: createWrapper(queryClient),
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const query = queryClient.getQueryCache().find({
      queryKey: ["accounts", "usage-reset-credits", accountId],
    });
    const refetchInterval = (query?.options as { refetchInterval?: unknown } | undefined)
      ?.refetchInterval;
    expect(refetchInterval).toBeUndefined();
  });
});
