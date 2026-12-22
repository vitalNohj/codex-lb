import { act, cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import type { LimitRuleCreate } from "@/features/api-keys/schemas";
import i18n from "@/i18n";
import { createAccountSummary, createApiKey } from "@/test/mocks/factories";
import { server } from "@/test/mocks/server";
import { renderWithProviders } from "@/test/utils";

import { ApiKeyEditDialog } from "./api-key-edit-dialog";
import { hasLimitRuleChanges } from "./limit-rules-utils";

describe("ApiKeyEditDialog", () => {
  it("loads the stored Astra notes preference and lets the user turn it off", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({ autoEnableAstraNotes: true })}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );
    const checkbox = screen.getByRole("checkbox", { name: "Experimental Astra notes" });
    expect(checkbox).toBeChecked();
    await user.click(checkbox);
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit.mock.calls[0][0].autoEnableAstraNotes).toBe(false);
  });
  function ControlledApiKeyEditDialog({
    apiKey = createApiKey({ allowedModels: [] }),
  }: {
    apiKey?: ReturnType<typeof createApiKey>;
  }) {
    const [open, setOpen] = useState(true);
    return (
      <ApiKeyEditDialog
        open={open}
        busy={false}
        apiKey={apiKey}
        onOpenChange={setOpen}
        onSubmit={vi.fn().mockResolvedValue(undefined)}
      />
    );
  }

  it("labels the reasoning effort trigger with its field and state", () => {
    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({ allowedReasoningEfforts: ["low"] })}
        onOpenChange={vi.fn()}
        onSubmit={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("button", { name: "Allowed efforts: 1 effort selected" }),
    ).toBeInTheDocument();
  });

  it("omits limits from payload when only name changes", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    const apiKey = createApiKey();

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={apiKey}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    const nameInput = screen.getByLabelText("Name");
    await user.clear(nameInput);
    await user.type(nameInput, "Renamed key");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    const payload = onSubmit.mock.calls[0][0];
    expect(payload.name).toBe("Renamed key");
    expect(payload.applyToCodexModel).toBe(false);
    expect(payload.rateLimitAsPaymentRequired).toBe(false);
    expect("assignedAccountIds" in payload).toBe(false);
    expect("limits" in payload).toBe(false);
  });

  it("overrides usage sections while shared and restores them when unshared", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    const sections = "upstream_limits,account_pool_usage,reset_credits";

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({ usageSections: sections })}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    const sharedToggle = screen.getByRole("checkbox", { name: "Shared key" });
    const picker = screen.getByRole("button", { name: "All sections" });
    expect(sharedToggle).not.toBeChecked();
    expect(picker).toBeEnabled();

    await user.click(sharedToggle);
    expect(sharedToggle).toBeChecked();
    expect(picker).toBeDisabled();
    expect(picker).toHaveAccessibleDescription(/Overridden while Shared key is on/);
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });
    // The stored sections travel unchanged with the flag.
    expect(onSubmit.mock.calls[0][0]).toMatchObject({ isShared: true, usageSections: sections });

    await user.click(sharedToggle);
    expect(picker).toBeEnabled();
    expect(screen.queryByText(/Overridden while Shared key is on/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(2);
    });
    expect(onSubmit.mock.calls[1][0]).toMatchObject({ isShared: false, usageSections: sections });
  });

  it("shows an existing shared key as shared with its sections kept", () => {
    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({ isShared: true, usageSections: "upstream_limits" })}
        onOpenChange={vi.fn()}
        onSubmit={vi.fn()}
      />,
    );

    expect(screen.getByRole("checkbox", { name: "Shared key" })).toBeChecked();
    expect(screen.getByRole("button", { name: "Upstream limits" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "What is a shared key?" })).toBeInTheDocument();
  });

  it("explains the shared key in its help tooltip", async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey()}
        onOpenChange={vi.fn()}
        onSubmit={vi.fn()}
      />,
    );

    await user.hover(screen.getByRole("button", { name: "What is a shared key?" }));

    expect(await screen.findByRole("tooltip")).toHaveTextContent(/give to a friend or client/);
  });

  it("submits reset credits when an admin enables them on an existing key", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({ usageSections: "upstream_limits" })}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Upstream limits" }));
    expect(screen.getByRole("menuitemcheckbox", { name: "Reset credits" })).not.toBeChecked();
    await user.click(screen.getByRole("menuitemcheckbox", { name: "Reset credits" }));
    await user.keyboard("{Escape}");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });
    expect(onSubmit.mock.calls[0][0].usageSections).toBe("upstream_limits,reset_credits");
  });

  it("omits limits from payload when only isActive changes", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    const apiKey = createApiKey();

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={apiKey}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    const activeRow = screen.getByText("Active").closest("div");
    if (!activeRow) throw new Error("Active row not found");
    await user.click(within(activeRow).getByRole("switch"));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    const payload = onSubmit.mock.calls[0][0];
    expect(payload.isActive).toBe(false);
    expect("assignedAccountIds" in payload).toBe(false);
    expect("limits" in payload).toBe(false);
  });

  it("renders and clears the transport policy override", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    const apiKey = createApiKey({ transportPolicyOverride: "always_http" });

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={apiKey}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    expect(screen.getByRole("combobox", { name: "HTTP client routing" })).toHaveTextContent(
      "Prefer request/response",
    );

    await user.click(screen.getByRole("combobox", { name: "HTTP client routing" }));
    await user.click(await screen.findByRole("option", { name: "Follow global default" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    expect(onSubmit.mock.calls[0][0].transportPolicyOverride).toBeNull();
  });

  it("includes limits when actual limit values change", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    const apiKey = createApiKey();

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={apiKey}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    const tokenLimitInput = screen.getByDisplayValue(String(apiKey.limits[0].maxValue));
    await user.clear(tokenLimitInput);
    await user.type(tokenLimitInput, "999999");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    const payload = onSubmit.mock.calls[0][0];
    expect("assignedAccountIds" in payload).toBe(false);
    expect(payload.limits).toEqual([
      {
        limitType: "total_tokens",
        limitWindow: "weekly",
        maxValue: 999999,
        modelFilter: null,
        modelFilters: [],
        reasoningEffort: null,
      },
    ]);
  });

  it("keeps an overall limit and a group rule together on save", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    const apiKey = createApiKey({
      limits: [
        {
          id: 1,
          limitType: "cost_usd",
          limitWindow: "lifetime",
          maxValue: 500_000_000,
          currentValue: 0,
          modelFilter: null,
          modelFilters: [],
          resetAt: null,
        },
        {
          id: 2,
          limitType: "total_tokens",
          limitWindow: "weekly",
          maxValue: 1000,
          currentValue: 0,
          modelFilter: "gpt-5.4",
          modelFilters: ["gpt-5.4"],
          reasoningEffort: "high",
          resetAt: "2026-01-08T00:00:00Z",
        },
      ],
    });

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={apiKey}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    expect(screen.queryByText("Overall limit (all models)")).not.toBeInTheDocument();
    expect(screen.getByLabelText("One-time (never resets) cost limit ($)")).toHaveDisplayValue("500");
    const [overallWindow] = screen.getAllByRole("combobox", { name: "Window" });
    expect(overallWindow).toHaveTextContent("One-time (never resets)");
    expect(screen.getAllByRole("combobox", { name: "Reasoning effort" })).toHaveLength(1);
    const groupCard = screen.getByText("Limit rule").closest(".rounded-lg");
    expect(groupCard).not.toBeNull();
    expect(within(groupCard as HTMLElement).getByRole("combobox", { name: "Reasoning effort" })).toHaveTextContent("High");

    const costInput = screen.getByLabelText("One-time (never resets) cost limit ($)");
    await user.clear(costInput);
    await user.type(costInput, "600");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    expect(onSubmit.mock.calls[0][0].limits).toEqual([
      {
        limitType: "cost_usd",
        limitWindow: "lifetime",
        maxValue: 600_000_000,
        modelFilter: null,
        modelFilters: [],
        reasoningEffort: null,
      },
      {
        limitType: "total_tokens",
        limitWindow: "weekly",
        maxValue: 1000,
        modelFilter: "gpt-5.4",
        modelFilters: ["gpt-5.4"],
        reasoningEffort: "high",
      },
    ]);
  });

  it("does not drop the overall limit when advanced mode is toggled before save", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey()}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    await user.click(screen.getByRole("switch", { name: "Advanced" }));
    expect(screen.queryByText("Overall limit (all models)")).not.toBeInTheDocument();
    expect(screen.getByText("Add limit rule")).toBeInTheDocument();
    expect(screen.getByLabelText("Weekly token limit")).toHaveDisplayValue("1000000");

    await user.click(screen.getByRole("switch", { name: "Advanced" }));
    const nameInput = screen.getByLabelText("Name");
    await user.clear(nameInput);
    await user.type(nameInput, "Renamed key");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });
    expect(onSubmit.mock.calls[0][0].name).toBe("Renamed key");
    expect("limits" in onSubmit.mock.calls[0][0]).toBe(false);
  });

  it("shows the overall usage bar before a model rule", () => {
    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({
          limits: [
            {
              id: 2,
              limitType: "total_tokens",
              limitWindow: "weekly",
              maxValue: 50,
              currentValue: 10,
              modelFilter: "gpt-5.4",
              modelFilters: ["gpt-5.4"],
              resetAt: "2026-01-08T00:00:00Z",
            },
            {
              id: 1,
              limitType: "cost_usd",
              limitWindow: "weekly",
              maxValue: 5_000_000,
              currentValue: 0,
              modelFilter: null,
              modelFilters: [],
              resetAt: "2026-01-08T00:00:00Z",
            },
          ],
        })}
        onOpenChange={vi.fn()}
        onSubmit={vi.fn()}
      />,
    );

    const usage = screen.getByText("Current usage").parentElement;
    expect(usage).not.toBeNull();
    const text = usage?.textContent ?? "";
    const overallAt = text.indexOf("Cost (Weekly, All models)");
    const ruleAt = text.indexOf("Tokens (Weekly, gpt-5.4)");
    expect(overallAt).toBeGreaterThanOrEqual(0);
    expect(ruleAt).toBeGreaterThan(overallAt);
  });

  it("localizes current-usage labels while preserving model IDs and amounts", async () => {
    const previousLanguage = i18n.language;
    const resetAt = "2026-01-08T00:00:00Z";
    const apiKey = createApiKey({
      limits: [
        {
          id: 1,
          limitType: "total_tokens",
          limitWindow: "weekly",
          maxValue: 1_500_000,
          currentValue: 10_200,
          modelFilter: "gpt-5.1",
          resetAt,
        },
        {
          id: 2,
          limitType: "cost_usd",
          limitWindow: "monthly",
          maxValue: 12_000_000,
          currentValue: 1_500_000,
          modelFilter: null,
          resetAt,
        },
        {
          id: 3,
          limitType: "input_tokens",
          limitWindow: "5h",
          maxValue: 1_500_000_000,
          currentValue: 10_200,
          modelFilter: "gpt-5.4",
          resetAt,
        },
        {
          id: 4,
          limitType: "output_tokens",
          limitWindow: "7d",
          maxValue: 1_500_000,
          currentValue: 1_500_000,
          modelFilter: "gpt-5.5",
          resetAt,
        },
        {
          id: 5,
          limitType: "credits",
          limitWindow: "daily",
          maxValue: 1_500_000_000,
          currentValue: 1_500_000,
          modelFilter: null,
          resetAt,
        },
      ],
    });

    try {
      await act(async () => {
        await i18n.changeLanguage("en");
      });
      renderWithProviders(
        <ApiKeyEditDialog
          open
          busy={false}
          apiKey={apiKey}
          onOpenChange={vi.fn()}
          onSubmit={vi.fn()}
        />,
      );

      const currentUsage = screen.getByText("Current usage").parentElement;
      if (!currentUsage) throw new Error("Current usage section not found");
      const usageBars = within(currentUsage);
      expect(usageBars.getByText("Tokens (Weekly, gpt-5.1)")).toBeInTheDocument();
      expect(usageBars.getByText("10.2K / 1.5M")).toBeInTheDocument();

      await act(async () => {
        await i18n.changeLanguage("ja");
      });

      expect(usageBars.getByText("トークン (週次, gpt-5.1)")).toBeInTheDocument();
      expect(usageBars.getByText("10.2K / 1.5M")).toBeInTheDocument();
      expect(usageBars.getByText("コスト (月次, すべてのモデル)")).toBeInTheDocument();
      expect(usageBars.getByText("$1.50 / $12.00")).toBeInTheDocument();
      expect(usageBars.getByText("入力トークン (5h, gpt-5.4)")).toBeInTheDocument();
      expect(usageBars.getByText("10.2K / 1.5B")).toBeInTheDocument();
      expect(usageBars.getByText("出力トークン (7d, gpt-5.5)")).toBeInTheDocument();
      expect(usageBars.getByText("1.5M / 1.5M")).toBeInTheDocument();
      expect(usageBars.getByText("クレジット (日次, すべてのモデル)")).toBeInTheDocument();
      expect(usageBars.getByText("1.5M / 1.5B")).toBeInTheDocument();
    } finally {
      cleanup();
      await act(async () => {
        await i18n.changeLanguage(previousLanguage);
      });
    }
  });

  it("keeps the dialog open when submit fails", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockRejectedValue(new Error("boom update"));
    const onOpenChange = vi.fn();

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey()}
        onOpenChange={onOpenChange}
        onSubmit={onSubmit}
      />,
    );

    const nameInput = screen.getByLabelText("Name");
    await user.clear(nameInput);
    await user.type(nameInput, "Renamed key");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog", { name: "Edit API key" })).toBeInTheDocument();
    expect(screen.getByLabelText("Name")).toHaveValue("Renamed key");
  });

  it("preserves a malformed fail-closed reasoning policy on unrelated edits", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({ allowedReasoningEfforts: [] })}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    const nameInput = screen.getByLabelText("Name");
    await user.clear(nameInput);
    await user.type(nameInput, "Renamed malformed-policy key");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    expect(onSubmit.mock.calls[0][0].name).toBe("Renamed malformed-policy key");
    expect("allowedReasoningEfforts" in onSubmit.mock.calls[0][0]).toBe(false);
  });

  it("submits selected assigned accounts", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    server.use(
      http.get("/api/accounts", () =>
        HttpResponse.json({
          accounts: [
            createAccountSummary(),
            createAccountSummary({
              accountId: "acc_secondary",
              email: "secondary@example.com",
              displayName: "secondary@example.com",
            }),
          ],
        }),
      ),
    );

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey()}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    await user.click(await screen.findByRole("button", { name: "All accounts" }));
    await user.click(screen.getByRole("menuitemcheckbox", { name: /primary@example\.com/i }));
    await user.click(screen.getByRole("menuitemcheckbox", { name: /secondary@example\.com/i }));
    await user.keyboard("{Escape}");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    const payload = onSubmit.mock.calls[0][0];
    expect(payload.assignedAccountIds).toEqual(["acc_primary", "acc_secondary"]);
  });

  it("keeps the dialog open when selecting portalled model and account menu items", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/accounts", () =>
        HttpResponse.json({
          accounts: [
            createAccountSummary(),
            createAccountSummary({
              accountId: "acc_secondary",
              email: "secondary@example.com",
              displayName: "secondary@example.com",
            }),
          ],
        }),
      ),
    );

    renderWithProviders(<ControlledApiKeyEditDialog />);

    await user.click(await screen.findByRole("button", { name: "All models" }));
    // Each item renders the display name above the raw id, so the accessible
    // name carries both. Matching the exact id alone never hits.
    await user.click(await screen.findByRole("menuitemcheckbox", { name: /^GPT 5\.1gpt-5\.1$/ }));
    await user.keyboard("{Escape}");

    expect(await screen.findByRole("dialog", { name: "Edit API key" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "1 model selected" })).toBeInTheDocument();

    await user.click(await screen.findByRole("button", { name: "All accounts" }));
    await user.click(await screen.findByRole("menuitemcheckbox", { name: /primary@example\.com/i }));
    await user.keyboard("{Escape}");

    expect(await screen.findByRole("dialog", { name: "Edit API key" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "1 account selected" })).toBeInTheDocument();
  });

  it("omits assigned accounts when editing an unrelated field", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({ assignedAccountIds: ["acc_primary"] })}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    const nameInput = screen.getByLabelText("Name");
    await user.clear(nameInput);
    await user.type(nameInput, "Renamed key");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    const payload = onSubmit.mock.calls[0][0];
    expect(payload.name).toBe("Renamed key");
    expect("assignedAccountIds" in payload).toBe(false);
  });

  it("submits an empty assigned account list when clearing scoped accounts", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({ assignedAccountIds: ["acc_primary"] })}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    await user.click(await screen.findByRole("button", { name: "1 account selected" }));
    await user.click(screen.getByRole("menuitemcheckbox", { name: "All accounts" }));
    await user.keyboard("{Escape}");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    const payload = onSubmit.mock.calls[0][0];
    expect(payload.assignedAccountIds).toEqual([]);
  });

  it("submits an empty assigned account list when a scoped key loses its assigned accounts", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({
          accountAssignmentScopeEnabled: true,
          assignedAccountIds: [],
        })}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    const nameInput = screen.getByLabelText("Name");
    await user.clear(nameInput);
    await user.type(nameInput, "Renamed key");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    const payload = onSubmit.mock.calls[0][0];
    expect(payload.name).toBe("Renamed key");
    expect(payload.assignedAccountIds).toEqual([]);
  });

  it("keeps a deny-all source scope when editing an unrelated field", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({
          sourceAssignmentScopeEnabled: true,
          assignedSourceIds: [],
        })}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    const nameInput = screen.getByLabelText("Name");
    await user.clear(nameInput);
    await user.type(nameInput, "Renamed key");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    const payload = onSubmit.mock.calls[0][0];
    expect(payload.name).toBe("Renamed key");
    expect("assignedSourceIds" in payload).toBe(false);
  });

  it("submits an empty source list when explicitly removing a deny-all source scope", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({
          sourceAssignmentScopeEnabled: true,
          assignedSourceIds: [],
        })}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    await user.click(
      screen.getByRole("checkbox", { name: "Remove source restriction (allow all sources)" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    expect(onSubmit.mock.calls[0][0].assignedSourceIds).toEqual([]);
  });

  it("submits the codex /model checkbox value", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey()}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    await user.click(screen.getByRole("checkbox", { name: "Apply to codex /model" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    expect(onSubmit.mock.calls[0][0].applyToCodexModel).toBe(true);
  });

  it("shows the stored codex /model checkbox value", () => {
    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({ applyToCodexModel: true })}
        onOpenChange={vi.fn()}
        onSubmit={vi.fn()}
      />,
    );

    expect(screen.getByRole("checkbox", { name: "Apply to codex /model" })).toBeChecked();
  });

  it("submits the 402-instead-of-429 checkbox value", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey()}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    const checkbox = screen.getByRole("checkbox", { name: "Send 402 instead of 429" });
    expect(checkbox).not.toBeChecked();
    expect(checkbox).toHaveAccessibleDescription(/fallback model at once/);
    await user.click(checkbox);
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    expect(onSubmit.mock.calls[0][0].rateLimitAsPaymentRequired).toBe(true);
  });

  it("keeps a stored 402-instead-of-429 flag on unrelated edits", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({ rateLimitAsPaymentRequired: true })}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    expect(screen.getByRole("checkbox", { name: "Send 402 instead of 429" })).toBeChecked();
    const nameInput = screen.getByLabelText("Name");
    await user.clear(nameInput);
    await user.type(nameInput, "Kodus");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    expect(onSubmit.mock.calls[0][0].rateLimitAsPaymentRequired).toBe(true);
  });

  it("submits opportunistic traffic class", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey()}
        onOpenChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    await user.click(screen.getByRole("combobox", { name: /traffic class/i }));
    await user.click(await screen.findByRole("option", { name: /opportunistic/i }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    expect(onSubmit.mock.calls[0][0].trafficClass).toBe("opportunistic");
  });

  it("shows the stored traffic class value", () => {
    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({ trafficClass: "opportunistic" })}
        onOpenChange={vi.fn()}
        onSubmit={vi.fn()}
      />,
    );

    const trafficClassSelect = screen.getByRole("combobox", { name: /traffic class/i });
    expect(trafficClassSelect).toHaveTextContent("Opportunistic");
  });

  it("shows the stored Ultrafast service tier", () => {
    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({ enforcedServiceTier: "ultrafast" })}
        onOpenChange={vi.fn()}
        onSubmit={vi.fn()}
      />,
    );

    expect(screen.getByRole("combobox", { name: /enforced service tier/i })).toHaveTextContent("Ultrafast");
  });

  it("shows every model on the current usage bar", () => {
    renderWithProviders(
      <ApiKeyEditDialog
        open
        busy={false}
        apiKey={createApiKey({
          limits: [
            {
              id: 4,
              limitType: "cost_usd",
              limitWindow: "weekly",
              maxValue: 500_000_000,
              currentValue: 0,
              modelFilter: null,
              modelFilters: ["gpt-5.1", "gpt-5.4"],
              resetAt: "2026-01-08T00:00:00Z",
            },
          ],
        })}
        onOpenChange={vi.fn()}
        onSubmit={vi.fn()}
      />,
    );

    expect(screen.getByText("Cost (Weekly, gpt-5.1, gpt-5.4)")).toBeInTheDocument();
  });
});

describe("hasLimitRuleChanges", () => {
  it("treats reordered identical rule sets as unchanged", () => {
    const initial: LimitRuleCreate[] = [
      { limitType: "total_tokens", limitWindow: "weekly", maxValue: 1000, modelFilter: null },
      { limitType: "cost_usd", limitWindow: "monthly", maxValue: 1_500_000, modelFilter: "gpt-5.1" },
    ];
    const reordered: LimitRuleCreate[] = [initial[1], initial[0]];

    expect(hasLimitRuleChanges(initial, reordered)).toBe(false);
  });
});
