import { QueryClient } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { MemoryRouter } from "react-router-dom";
import { toast } from "sonner";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SidecarAuthAccountSchema, type AccountSummary } from "@/features/accounts/schemas";
import { ClaudeAuthCard } from "@/features/dashboard/components/account-card";
import { AccountList } from "@/features/dashboard/components/account-list";
import { useDashboard } from "@/features/dashboard/hooks/use-dashboard";
import { usePrivacyStore } from "@/hooks/use-privacy";
import { createAccountSummary, createDashboardOverview } from "@/test/mocks/factories";
import { server } from "@/test/mocks/server";
import { renderWithProviders } from "@/test/utils";

afterEach(() => {
  act(() => {
    usePrivacyStore.setState({ blurred: false });
  });
});

describe("AccountList", () => {
  function rowNames() {
    return screen.getAllByTestId("account-list-row").map((row) => {
      const paragraph = within(row).getAllByText(/Account$/)[0];
      return paragraph.textContent;
    });
  }

  it("renders a compact list with subscription and purchased credits", () => {
    render(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "acc-1",
            displayName: "Primary Account",
            email: "primary@example.com",
            status: "active",
            creditsBalance: 42.5,
            remainingCreditsSecondary: 5_065.2,
            limitWarmupEnabled: true,
          }),
        ]}
      />,
    );

    expect(screen.getByTestId("dashboard-account-list")).toBeInTheDocument();
    expect(screen.getByText("Primary Account")).toBeInTheDocument();
    expect(screen.getByText("primary@example.com")).toBeInTheDocument();
    expect(screen.getByText("Active")).toBeInTheDocument();
    expect(screen.getByText("5h")).toBeInTheDocument();
    expect(screen.getByText("Weekly")).toBeInTheDocument();
    expect(screen.getAllByTestId("account-list-quota-meter")).toHaveLength(2);
    expect(screen.getByText("5065.20")).toBeInTheDocument();
    expect(screen.getByText("42.50")).toBeInTheDocument();
    expect(screen.getByText("On")).toBeInTheDocument();
    expect(screen.getByTestId("dashboard-account-list").firstElementChild).toHaveClass("min-w-[76rem]");
  });

  it("renders primary idle warm-up attempts as 5h", () => {
    const attemptedAt = new Date("2026-06-03T12:00:00Z").toISOString();
    const account = createAccountSummary({
      accountId: "acc-idle",
      displayName: "Idle Warmup Account",
      limitWarmupEnabled: true,
      limitWarmup: {
        window: "primary_idle",
        resetAt: 18_000,
        status: "succeeded",
        model: "gpt-5.1-codex-mini",
        attemptedAt,
        completedAt: attemptedAt,
        errorCode: null,
        errorMessage: null,
      },
    });

    render(<AccountList accounts={[account]} />);

    const row = screen.getByTestId("account-list-row");
    expect(within(row).getByText((text) => text.includes("Succeeded | 5h |"))).toBeInTheDocument();
  });

  it("exposes account actions from list rows", async () => {
    const user = userEvent.setup();
    const onAction = vi.fn();
    const account = createAccountSummary({
      accountId: "acc-paused",
      displayName: "Paused Account",
      status: "paused",
      limitWarmupEnabled: false,
      availableResetCredits: 1,
      resetCreditNearestExpiresAt: "2026-01-03T12:00:00.000Z",
    });

    render(<AccountList accounts={[account]} onAction={onAction} />);

    const resetButton = screen.getByRole("button", { name: "Redeem reset credit for Paused Account" });
    expect(resetButton).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "View details for Paused Account" }));
    await user.click(resetButton);
    await user.click(screen.getByRole("button", { name: "Enable limit warm-up for Paused Account" }));
    await user.click(screen.getByRole("button", { name: "Resume Paused Account" }));

    expect(onAction).toHaveBeenNthCalledWith(1, account, "details");
    expect(onAction).toHaveBeenNthCalledWith(2, account, "warmup-toggle");
    expect(onAction).toHaveBeenNthCalledWith(3, account, "resume");
    expect(onAction).not.toHaveBeenCalledWith(account, "reset-credit");
  });

  it("blurs list identity text when privacy mode is enabled", () => {
    act(() => {
      usePrivacyStore.setState({ blurred: true });
    });

    const { container } = render(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "acc-private",
            displayName: "Private Account",
            email: "private@example.com",
          }),
        ]}
      />,
    );

    expect(screen.getByText("Private Account")).toBeInTheDocument();
    expect(container.querySelector(".privacy-blur")).not.toBeNull();
  });

  it("sorts by account header and toggles direction", async () => {
    const user = userEvent.setup();
    render(
      <AccountList
        accounts={[
          createAccountSummary({ accountId: "acc-b", displayName: "Beta Account" }),
          createAccountSummary({ accountId: "acc-a", displayName: "Alpha Account" }),
          createAccountSummary({ accountId: "acc-c", displayName: "Charlie Account" }),
        ]}
      />,
    );

    expect(rowNames()).toEqual(["Beta Account", "Alpha Account", "Charlie Account"]);

    await user.click(screen.getByRole("button", { name: "Account" }));

    expect(rowNames()).toEqual(["Alpha Account", "Beta Account", "Charlie Account"]);
    expect(screen.getByRole("button", { name: "Account, sorted ascending" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Account, sorted ascending" }));

    expect(rowNames()).toEqual(["Charlie Account", "Beta Account", "Alpha Account"]);
    await user.click(screen.getByRole("button", { name: "Account, sorted descending" }));
    expect(rowNames()).toEqual(["Alpha Account", "Beta Account", "Charlie Account"]);
  });

  it("sorts every compact row before dividing the columns", async () => {
    const user = userEvent.setup();
    render(
      <AccountList compact accounts={[
        createAccountSummary({ accountId: "acc-d", displayName: "Delta Account" }),
        createAccountSummary({ accountId: "acc-a", displayName: "Alpha Account" }),
        createAccountSummary({ accountId: "acc-c", displayName: "Charlie Account" }),
        createAccountSummary({ accountId: "acc-b", displayName: "Beta Account" }),
      ]} />,
    );

    await user.click(screen.getAllByRole("button", { name: "Account" })[0]);

    expect(screen.getAllByTestId("account-compact-row").map((row) =>
      within(row).getByText(/ Account$/).textContent,
    )).toEqual(["Alpha Account", "Beta Account", "Charlie Account", "Delta Account"]);
  });

  it("uses controlled sort state and reports the next header sort", async () => {
    const user = userEvent.setup();
    const onSortChange = vi.fn();
    render(
      <AccountList
        accounts={[
          createAccountSummary({ accountId: "acc-b", displayName: "Beta Account" }),
          createAccountSummary({ accountId: "acc-a", displayName: "Alpha Account" }),
        ]}
        sort={{ key: "account", direction: "asc" }}
        onSortChange={onSortChange}
      />,
    );

    expect(rowNames()).toEqual(["Alpha Account", "Beta Account"]);

    await user.click(screen.getByRole("button", { name: "Account, sorted ascending" }));

    expect(onSortChange).toHaveBeenCalledWith({ key: "account", direction: "desc" });
  });

  it("sorts quota by the lowest visible remaining quota percent", async () => {
    const user = userEvent.setup();
    render(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "acc-healthy",
            displayName: "Healthy Account",
            usage: { primaryRemainingPercent: 91, secondaryRemainingPercent: 88 },
          }),
          createAccountSummary({
            accountId: "acc-low",
            displayName: "Low Account",
            usage: { primaryRemainingPercent: 62, secondaryRemainingPercent: 4 },
          }),
          createAccountSummary({
            accountId: "acc-mid",
            displayName: "Middle Account",
            usage: { primaryRemainingPercent: 50, secondaryRemainingPercent: 40 },
          }),
        ]}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Quota" }));

    expect(rowNames()).toEqual(["Low Account", "Middle Account", "Healthy Account"]);
  });

  it("sorts accounts with missing quota telemetry after real quota values", async () => {
    const user = userEvent.setup();
    render(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "acc-unknown",
            displayName: "Unknown Account",
            usage: {
              primaryRemainingPercent: null,
              secondaryRemainingPercent: null,
              monthlyRemainingPercent: null,
            },
          }),
          createAccountSummary({
            accountId: "acc-empty",
            displayName: "Empty Account",
            usage: { primaryRemainingPercent: 0, secondaryRemainingPercent: 0 },
          }),
          createAccountSummary({
            accountId: "acc-low",
            displayName: "Low Account",
            usage: { primaryRemainingPercent: 18, secondaryRemainingPercent: 12 },
          }),
        ]}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Quota" }));

    expect(rowNames()).toEqual(["Empty Account", "Low Account", "Unknown Account"]);

    await user.click(screen.getByRole("button", { name: "Quota, sorted ascending" }));

    expect(rowNames()).toEqual(["Low Account", "Empty Account", "Unknown Account"]);
  });

  it("sorts purchased credits without replacing subscription quota", async () => {
    const user = userEvent.setup();
    render(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "acc-unknown",
            displayName: "Unknown Account",
            creditsBalance: null,
            remainingCreditsPrimary: null,
            remainingCreditsSecondary: null,
            remainingCreditsMonthly: null,
          }),
          createAccountSummary({
            accountId: "acc-empty",
            displayName: "Empty Account",
            creditsBalance: 0,
          }),
          createAccountSummary({
            accountId: "acc-low",
            displayName: "Low Account",
            creditsBalance: 2.5,
          }),
        ]}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Purchased" }));

    expect(rowNames()).toEqual(["Empty Account", "Low Account", "Unknown Account"]);

    await user.click(screen.getByRole("button", { name: "Purchased, sorted ascending" }));

    expect(rowNames()).toEqual(["Low Account", "Empty Account", "Unknown Account"]);
  });

  it("expands a Claude sidecar account into one list row per auth account", () => {
    renderWithProviders(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "claude-sidecar",
            displayName: "CLI Proxy API",
            planType: "claude",
            status: "active",
            synthetic: true,
            kind: "sidecar",
            provider: "claude",
            usage: null,
            sidecarAuths: [
              {
                name: "claude-1",
                authIndex: "0",
                email: "one@example.com",
                paused: false,
                quotaExceeded: false,
                modelsExceeded: [],
                excludedModels: [],
                excludedModelsState: "available",
                success: 0,
                failed: 0,
                usageSource: "oauth_usage",
                primaryRemainingPercent: 75,
                secondaryRemainingPercent: 96,
              },
              {
                name: "claude-2",
                authIndex: "1",
                email: "two@example.com",
                paused: true,
                quotaExceeded: false,
                modelsExceeded: [],
                excludedModels: [],
                excludedModelsState: "available",
                success: 0,
                failed: 0,
                usageSource: "oauth_usage",
                primaryRemainingPercent: 100,
                secondaryRemainingPercent: 38,
              },
            ],
          }),
        ]}
        onAction={vi.fn()}
      />,
    );

    expect(screen.getAllByTestId("account-list-row")).toHaveLength(2);
    expect(screen.getByText("one@example.com")).toBeInTheDocument();
    expect(screen.getByText("two@example.com")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Pause one@example.com" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Resume two@example.com" })).toBeInTheDocument();
    expect(screen.getByText("Paused")).toBeInTheDocument();
  });

  it("changes Pause on one click, then rolls back only the failed sign-in", async () => {
    const user = userEvent.setup();
    const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");
    const account = createAccountSummary({
      accountId: "claude-sidecar",
      synthetic: true,
      kind: "sidecar",
      provider: "claude",
      sidecarAuths: ["one", "two"].map((name) =>
        SidecarAuthAccountSchema.parse({ name, provider: "claude", email: `${name}@example.com` }),
      ),
    });
    const overview = createDashboardOverview({ accounts: [account] });
    const queryClient = new QueryClient();
    const overviewKey = ["dashboard", "overview", "7d"];
    queryClient.setQueryData(overviewKey, overview);
    queryClient.setQueryData(["accounts", "list"], { accounts: [account] });
    let finishFirst!: () => void;
    const pendingFirst = new Promise<void>((resolve) => { finishFirst = resolve; });
    const requests: unknown[] = [];
    let secondPaused = false;
    let overviewReads = 0;
    server.use(
      http.get("*/api/dashboard/overview", () => {
        overviewReads++;
        return HttpResponse.json({
          ...overview,
          accounts: [{ ...account, sidecarAuths: [account.sidecarAuths[0], { ...account.sidecarAuths[1], paused: secondPaused }] }],
        });
      }),
      http.put("*/api/claude-sidecar/routing/paused", async ({ request }) => {
        const body = await request.json() as { name: string; paused: boolean };
        requests.push(body);
        if (body.name === "one") {
          await pendingFirst;
          return HttpResponse.json({ status: "error", message: "Pause failed" });
        }
        secondPaused = body.paused;
        return HttpResponse.json({ status: "healthy" });
      }),
    );

    function CachedDashboard() {
      const { data } = useDashboard("7d");
      if (!data) return null;
      return (
        <>
          <section aria-label="Card">
            <ClaudeAuthCard account={data.accounts[0]} auth={data.accounts[0].sidecarAuths[0]} />
          </section>
          <section aria-label="List"><AccountList accounts={data.accounts} /></section>
        </>
      );
    }

    renderWithProviders(<CachedDashboard />, { queryClient });
    const card = within(screen.getByRole("region", { name: "Card" }));
    const list = within(screen.getByRole("region", { name: "List" }));
    const cachedAuths = () => queryClient.getQueryData<{ accounts: AccountSummary[] }>(["accounts", "list"])
      ?.accounts[0].sidecarAuths.map((auth) => auth.paused);
    try {
      await user.click(list.getByRole("button", { name: "Pause one@example.com" }));
      expect(await list.findByRole("button", { name: "Resume one@example.com" })).toBeDisabled();
      expect(card.getByRole("button", { name: "Resume one@example.com" })).toBeDisabled();
      expect(cachedAuths()).toEqual([true, false]);

      const secondButton = list.getByRole("button", { name: "Pause two@example.com" });
      expect(secondButton).toBeEnabled();
      const readsBeforeSecondPause = overviewReads;
      await user.click(secondButton);
      await waitFor(() => {
        expect(list.getByRole("button", { name: "Resume two@example.com" })).toBeEnabled();
        expect(overviewReads).toBeGreaterThan(readsBeforeSecondPause);
        expect(queryClient.getQueryState(overviewKey)?.fetchStatus).toBe("idle");
      });
      expect(list.getByRole("button", { name: "Resume one@example.com" })).toBeDisabled();
      expect(cachedAuths()).toEqual([true, true]);
    } finally {
      finishFirst();
    }
    await waitFor(() => expect(list.getByRole("button", { name: "Pause one@example.com" })).toBeEnabled());
    expect(card.getByRole("button", { name: "Pause one@example.com" })).toBeEnabled();
    expect(list.getByRole("button", { name: "Resume two@example.com" })).toBeEnabled();
    expect(cachedAuths()).toEqual([false, true]);
    expect(toastError).toHaveBeenCalledWith("Pause failed");

    await user.click(list.getByRole("button", { name: "Resume two@example.com" }));
    await waitFor(() => expect(list.getByRole("button", { name: "Pause two@example.com" })).toBeEnabled());
    expect(cachedAuths()).toEqual([false, false]);
    expect(requests).toEqual([
      { name: "one", paused: true },
      { name: "two", paused: true },
      { name: "two", paused: false },
    ]);
  });

  it("shows Rate limited and Resume for a held CLI Proxy API auth row", () => {
    renderWithProviders(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "claude-sidecar",
            displayName: "CLI Proxy API",
            planType: "claude",
            status: "rate_limited",
            synthetic: true,
            kind: "sidecar",
            provider: "claude",
            usage: null,
            sidecarAuths: [
              {
                name: "claude-1",
                authIndex: "0",
                email: "held@example.com",
                status: "rate_limited",
                paused: true,
                quotaExceeded: false,
                modelsExceeded: [],
                excludedModels: [],
                excludedModelsState: "available",
                success: 0,
                failed: 0,
                usageSource: "oauth_usage",
                primaryRemainingPercent: 0,
                secondaryRemainingPercent: 70,
              },
            ],
          }),
        ]}
        onAction={vi.fn()}
      />,
    );

    expect(screen.getByText("Rate limited")).toBeInTheDocument();
    expect(screen.queryByText("Paused")).toBeNull();
    expect(screen.getByRole("button", { name: "Resume held@example.com" })).toBeInTheDocument();
  });

  it("summarizes auth exclusions in the existing list-row subtitle", () => {
    renderWithProviders(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "claude-sidecar",
            displayName: "CLI Proxy API",
            planType: "claude",
            status: "active",
            synthetic: true,
            kind: "sidecar",
            provider: "claude",
            usage: null,
            sidecarAuths: [
              {
                name: "claude-1",
                authIndex: "0",
                email: "one@example.com",
                provider: "claude",
                paused: false,
                quotaExceeded: false,
                modelsExceeded: [],
                excludedModels: ["claude-fable-*"],
                excludedModelsState: "available",
                success: 0,
                failed: 0,
                primaryRemainingPercent: 75,
                secondaryRemainingPercent: 96,
              },
              {
                name: "claude-2",
                authIndex: "1",
                email: "two@example.com",
                provider: "claude",
                paused: false,
                quotaExceeded: false,
                modelsExceeded: [],
                excludedModels: [],
                excludedModelsState: "available",
                success: 0,
                failed: 0,
                primaryRemainingPercent: 100,
                secondaryRemainingPercent: 38,
              },
            ],
          }),
        ]}
        onAction={vi.fn()}
      />,
    );

    expect(screen.getByText(/Excluded: Fable/)).toBeInTheDocument();
    expect(screen.getAllByText(/Excluded:/)).toHaveLength(1);
  });

  it("sorts subscription credits independently of purchased credits", async () => {
    const user = userEvent.setup();
    render(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "acc-high-quota",
            displayName: "High Quota Account",
            creditsBalance: 0,
            remainingCreditsSecondary: 5_000,
          }),
          createAccountSummary({
            accountId: "acc-low-quota",
            displayName: "Low Quota Account",
            creditsBalance: 100,
            remainingCreditsSecondary: 50,
          }),
        ]}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Subscription" }));

    expect(rowNames()).toEqual(["Low Quota Account", "High Quota Account"]);
  });

  it("hides the reset action when no reset credits are available", () => {
    render(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "acc-no-reset",
            displayName: "No Reset Account",
            availableResetCredits: 0,
            resetCreditNearestExpiresAt: null,
          }),
        ]}
      />,
    );

    expect(
      screen.queryByRole("button", { name: "Redeem reset credit for No Reset Account" }),
    ).not.toBeInTheDocument();
  });

  it("shows the banked reset count as a bubble on the reset button", () => {
    render(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "acc-reset",
            displayName: "Reset Account",
            availableResetCredits: 3,
          }),
        ]}
      />,
    );

    const resetButton = screen.getByRole("button", { name: "Redeem reset credit for Reset Account" });
    expect(within(resetButton).getByText("3")).toBeInTheDocument();
  });

  it("caps the reset count bubble at 99+", () => {
    render(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "acc-many-reset",
            displayName: "Many Reset Account",
            availableResetCredits: 120,
          }),
        ]}
      />,
    );

    const resetButton = screen.getByRole("button", { name: "Redeem reset credit for Many Reset Account" });
    expect(within(resetButton).getByText("99+")).toBeInTheDocument();
  });

  // Regression: same accumulating-exclusion bug in the list expander.
  it("does not expand a non-Claude synthetic into Claude auth rows", () => {
    renderWithProviders(
      <AccountList
        accounts={[
          createAccountSummary({
            accountId: "orcarouter-sidecar",
            displayName: "OrcaRouter",
            status: "active",
            synthetic: true,
            kind: "sidecar",
            provider: "orcarouter",
            usage: null,
            sidecarAuths: [
              {
                name: "orca-1",
                authIndex: "0",
                email: "orca-auth@example.com",
                paused: false,
                quotaExceeded: false,
                modelsExceeded: [],
                excludedModels: [],
                excludedModelsState: "available",
                success: 0,
                failed: 0,
              },
            ],
          }),
        ]}
        onAction={vi.fn()}
      />,
    );

    expect(screen.getAllByTestId("account-list-row")).toHaveLength(1);
    expect(screen.queryByText("orca-auth@example.com")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Pause orca-auth@example.com" })).not.toBeInTheDocument();
  });

  it("links the empty-account state to the Accounts page", () => {
    render(
      <MemoryRouter>
        <AccountList accounts={[]} />
      </MemoryRouter>,
    );

    expect(screen.getByRole("link", { name: "Add accounts" })).toHaveAttribute("href", "/accounts");
  });
});
