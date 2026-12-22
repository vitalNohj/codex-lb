import { beforeEach, describe, expect, it, vi } from "vitest";

function installLocalStorageMock() {
  const storage = new Map<string, string>();
  Object.defineProperty(window, "localStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => {
        storage.set(key, value);
      },
      removeItem: (key: string) => {
        storage.delete(key);
      },
      clear: () => {
        storage.clear();
      },
    },
  });
}

describe("useDashboardPreferencesStore", () => {
  beforeEach(() => {
    installLocalStorageMock();
    vi.resetModules();
  });

  it("defaults account view mode to cards", async () => {
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().accountViewMode).toBe("cards");
    expect(useDashboardPreferencesStore.getState().accountListSort).toBeNull();
    expect(useDashboardPreferencesStore.getState().refreshSeconds).toBe(15);
    expect(useDashboardPreferencesStore.getState().dashboardDisplayMode).toBe("weeklyPace");
    expect(window.localStorage.getItem("codex-lb-dashboard-account-view-mode")).toBe("cards");
    expect(window.localStorage.getItem("codex-lb-dashboard-account-list-sort")).toBeNull();
    expect(window.localStorage.getItem("codex-lb-dashboard-refresh-seconds")).toBe("15");
    expect(window.localStorage.getItem("codex-lb-dashboard-display-mode")).toBe("weeklyPace");
  });

  it("persists a valid dashboard refresh cadence", async () => {
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().setRefreshSeconds(5);

    expect(useDashboardPreferencesStore.getState().refreshSeconds).toBe(5);
    expect(window.localStorage.getItem("codex-lb-dashboard-refresh-seconds")).toBe("5");
  });

  it("restores a stored refresh cadence on initialize", async () => {
    window.localStorage.setItem("codex-lb-dashboard-refresh-seconds", "30");
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().refreshSeconds).toBe(30);
    expect(window.localStorage.getItem("codex-lb-dashboard-refresh-seconds")).toBe("30");
  });

  it("ignores an invalid stored refresh cadence", async () => {
    window.localStorage.setItem("codex-lb-dashboard-refresh-seconds", "7");
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().refreshSeconds).toBe(15);
    expect(window.localStorage.getItem("codex-lb-dashboard-refresh-seconds")).toBe("15");
  });

  it("persists account view mode updates", async () => {
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().setAccountViewMode("list");

    expect(useDashboardPreferencesStore.getState().accountViewMode).toBe("list");
    expect(window.localStorage.getItem("codex-lb-dashboard-account-view-mode")).toBe("list");
  });

  it("defaults request-log view mode to simplified", async () => {
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().requestLogViewMode).toBe("simplified");
    expect(window.localStorage.getItem("codex-lb-dashboard-request-log-view-mode")).toBe(
      "simplified",
    );
  });

  it("restores a stored expanded request-log view mode", async () => {
    window.localStorage.setItem("codex-lb-dashboard-request-log-view-mode", "expanded");
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().requestLogViewMode).toBe("expanded");
  });

  it("replaces an invalid stored request-log view mode with simplified", async () => {
    window.localStorage.setItem("codex-lb-dashboard-request-log-view-mode", "invalid");
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().requestLogViewMode).toBe("simplified");
    expect(window.localStorage.getItem("codex-lb-dashboard-request-log-view-mode")).toBe(
      "simplified",
    );
  });

  it("persists request-log view mode updates", async () => {
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().setRequestLogViewMode("expanded");

    expect(useDashboardPreferencesStore.getState().requestLogViewMode).toBe("expanded");
    expect(window.localStorage.getItem("codex-lb-dashboard-request-log-view-mode")).toBe(
      "expanded",
    );
  });

  it("defaults all account types to visible", async () => {
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().accountTypeVisibility).toEqual({
      codex: true,
      cliproxy: true,
      openrouter: true,
      omniroute: true,
      orcarouter: true,
      opencode_go: true,
      openai_compat: true,
    });
    expect(window.localStorage.getItem("codex-lb-dashboard-account-type-visibility")).toBe(
      JSON.stringify({
        codex: true,
        cliproxy: true,
        openrouter: true,
        orcarouter: true,
        omniroute: true,
        opencode_go: true,
        openai_compat: true,
      }),
    );
  });

  it("persists account type visibility updates for a single key", async () => {
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().setAccountTypeVisibility("openrouter", false);

    expect(useDashboardPreferencesStore.getState().accountTypeVisibility).toEqual({
      codex: true,
      cliproxy: true,
      openrouter: false,
      omniroute: true,
      orcarouter: true,
      opencode_go: true,
      openai_compat: true,
    });
    expect(window.localStorage.getItem("codex-lb-dashboard-account-type-visibility")).toBe(
      JSON.stringify({
        codex: true,
        cliproxy: true,
        openrouter: false,
        orcarouter: true,
        omniroute: true,
        opencode_go: true,
        openai_compat: true,
      }),
    );
  });

  it("hydrates preferences persisted before the orcarouter key existed without resetting other toggles", async () => {
    window.localStorage.setItem(
      "codex-lb-dashboard-account-type-visibility",
      JSON.stringify({ codex: true, cliproxy: false, openrouter: false, omniroute: true }),
    );
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().accountTypeVisibility).toEqual({
      codex: true,
      cliproxy: false,
      openrouter: false,
      omniroute: true,
      orcarouter: true,
      opencode_go: true,
      openai_compat: true,
    });
  });

  it("hydrates preferences persisted before the openai_compat key existed without resetting other toggles", async () => {
    window.localStorage.setItem(
      "codex-lb-dashboard-account-type-visibility",
      JSON.stringify({
        codex: true,
        cliproxy: false,
        openrouter: false,
        omniroute: true,
        orcarouter: true,
      }),
    );
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().accountTypeVisibility).toEqual({
      codex: true,
      cliproxy: false,
      openrouter: false,
      omniroute: true,
      orcarouter: true,
      opencode_go: true,
      openai_compat: true,
    });
  });

  it("hydrates preferences persisted before the opencode_go key existed without resetting other toggles", async () => {
    window.localStorage.setItem(
      "codex-lb-dashboard-account-type-visibility",
      JSON.stringify({
        codex: true,
        cliproxy: false,
        openrouter: false,
        omniroute: true,
        orcarouter: true,
        openai_compat: false,
      }),
    );
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().accountTypeVisibility).toEqual({
      codex: true,
      cliproxy: false,
      openrouter: false,
      omniroute: true,
      orcarouter: true,
      opencode_go: true,
      openai_compat: false,
    });
  });

  it("reads stored account type visibility on init and fills missing keys", async () => {
    window.localStorage.setItem(
      "codex-lb-dashboard-account-type-visibility",
      JSON.stringify({ codex: false }),
    );
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().accountTypeVisibility).toEqual({
      codex: false,
      cliproxy: true,
      openrouter: true,
      omniroute: true,
      orcarouter: true,
      opencode_go: true,
      openai_compat: true,
    });
  });

  it("restores a valid dashboard display mode", async () => {
    window.localStorage.setItem("codex-lb-dashboard-display-mode", "requestHeatmap");
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().dashboardDisplayMode).toBe("requestHeatmap");
  });

  it("falls back to weekly pace for an invalid dashboard display mode", async () => {
    window.localStorage.setItem("codex-lb-dashboard-display-mode", "invalid");
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().dashboardDisplayMode).toBe("weeklyPace");
    expect(window.localStorage.getItem("codex-lb-dashboard-display-mode")).toBe("weeklyPace");
  });

  it("persists dashboard display mode updates", async () => {
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().setDashboardDisplayMode("requestHeatmap");

    expect(useDashboardPreferencesStore.getState().dashboardDisplayMode).toBe("requestHeatmap");
    expect(window.localStorage.getItem("codex-lb-dashboard-display-mode")).toBe("requestHeatmap");
  });

  it("persists account list sort updates", async () => {
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().setAccountListSort({ key: "quota", direction: "asc" });

    expect(useDashboardPreferencesStore.getState().accountListSort).toEqual({ key: "quota", direction: "asc" });
    expect(window.localStorage.getItem("codex-lb-dashboard-account-list-sort")).toBe(
      JSON.stringify({ key: "quota", direction: "asc" }),
    );
  });

  it("migrates the legacy credits sort to purchased credits", async () => {
    window.localStorage.setItem(
      "codex-lb-dashboard-account-list-sort",
      JSON.stringify({ key: "credits", direction: "desc" }),
    );
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().accountListSort).toEqual({ key: "purchasedCredits", direction: "desc" });
    expect(window.localStorage.getItem("codex-lb-dashboard-account-list-sort")).toBe(
      JSON.stringify({ key: "purchasedCredits", direction: "desc" }),
    );
  });

  it("ignores invalid stored account list sort", async () => {
    window.localStorage.setItem(
      "codex-lb-dashboard-account-list-sort",
      JSON.stringify({ key: "invalid", direction: "desc" }),
    );
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();

    expect(useDashboardPreferencesStore.getState().accountListSort).toBeNull();
    expect(window.localStorage.getItem("codex-lb-dashboard-account-list-sort")).toBeNull();
  });

  it("defaults the accounts panel height to null and persists a resize", async () => {
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();
    expect(useDashboardPreferencesStore.getState().accountPanelHeight).toBeNull();

    useDashboardPreferencesStore.getState().setAccountPanelHeight(640.4);
    expect(useDashboardPreferencesStore.getState().accountPanelHeight).toBe(640);
    expect(window.localStorage.getItem("codex-lb-dashboard-account-panel-height")).toBe("640");

    useDashboardPreferencesStore.getState().setAccountPanelHeight(null);
    expect(useDashboardPreferencesStore.getState().accountPanelHeight).toBeNull();
    expect(window.localStorage.getItem("codex-lb-dashboard-account-panel-height")).toBeNull();
  });

  it("clamps a stored accounts panel height into bounds and drops garbage", async () => {
    window.localStorage.setItem("codex-lb-dashboard-account-panel-height", "12");
    const { useDashboardPreferencesStore, ACCOUNT_PANEL_MIN_HEIGHT_PX } = await import(
      "@/hooks/use-dashboard-preferences"
    );

    useDashboardPreferencesStore.getState().initializePreferences();
    expect(useDashboardPreferencesStore.getState().accountPanelHeight).toBe(ACCOUNT_PANEL_MIN_HEIGHT_PX);

    window.localStorage.setItem("codex-lb-dashboard-account-panel-height", "tall");
    useDashboardPreferencesStore.getState().initializePreferences();
    expect(useDashboardPreferencesStore.getState().accountPanelHeight).toBeNull();
  });

  it("defaults split view off and persists toggles", async () => {
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();
    expect(useDashboardPreferencesStore.getState().splitViewEnabled).toBe(false);

    useDashboardPreferencesStore.getState().setSplitViewEnabled(true);
    expect(useDashboardPreferencesStore.getState().splitViewEnabled).toBe(true);
    expect(window.localStorage.getItem("codex-lb-dashboard-split-view")).toBe("true");
  });

  it("restores a stored split view and ignores garbage", async () => {
    window.localStorage.setItem("codex-lb-dashboard-split-view", "true");
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    useDashboardPreferencesStore.getState().initializePreferences();
    expect(useDashboardPreferencesStore.getState().splitViewEnabled).toBe(true);

    window.localStorage.setItem("codex-lb-dashboard-split-view", "yes");
    useDashboardPreferencesStore.getState().initializePreferences();
    expect(useDashboardPreferencesStore.getState().splitViewEnabled).toBe(false);
  });

  it("keeps in-memory dashboard display mode when storage writes throw", async () => {
    const quotaError = new DOMException("Storage quota exceeded", "QuotaExceededError");
    Object.defineProperty(window, "localStorage", {
      configurable: true,
      value: {
        getItem: () => null,
        setItem: (key: string) => {
          if (key === "codex-lb-dashboard-display-mode") {
            throw quotaError;
          }
        },
        removeItem: () => {},
        clear: () => {},
      },
    });
    const { useDashboardPreferencesStore } = await import("@/hooks/use-dashboard-preferences");

    expect(() => useDashboardPreferencesStore.getState().initializePreferences()).not.toThrow();
    expect(useDashboardPreferencesStore.getState().dashboardDisplayMode).toBe("weeklyPace");
    expect(useDashboardPreferencesStore.getState().initialized).toBe(true);

    expect(() =>
      useDashboardPreferencesStore.getState().setDashboardDisplayMode("requestHeatmap"),
    ).not.toThrow();
    expect(useDashboardPreferencesStore.getState().dashboardDisplayMode).toBe("requestHeatmap");
  });
});
