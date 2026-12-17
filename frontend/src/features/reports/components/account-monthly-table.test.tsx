import userEvent from "@testing-library/user-event";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { csvCell, groupByUsageAccount } from "../account-monthly";
import type { UsageAccountMonthlyEntry } from "../schemas";
import { AccountMonthlyTable } from "./account-monthly-table";

function entry(overrides: Partial<UsageAccountMonthlyEntry>): UsageAccountMonthlyEntry {
  return {
    month: "2026-11",
    usageAccount: "acc-1",
    name: "codex@example.com",
    kind: "codex",
    requests: 0,
    errors: 0,
    inputTokens: 0,
    cachedInputTokens: 0,
    outputTokens: 0,
    reasoningTokens: 0,
    costUsd: 0,
    ...overrides,
  };
}

const DATA: UsageAccountMonthlyEntry[] = [
  entry({ month: "2026-10", requests: 10, errors: 1, inputTokens: 1_000, costUsd: 5 }),
  entry({ month: "2026-11", requests: 20, errors: 0, inputTokens: 2_000, costUsd: 7 }),
  entry({
    month: "2026-11",
    usageAccount: "sidecar:claude:c954787e3fa69f28",
    name: "first@example.com",
    kind: "sidecar",
    requests: 40,
    errors: 2,
    inputTokens: 5_000,
    cachedInputTokens: 4_000,
    outputTokens: 300,
    reasoningTokens: 100,
    costUsd: 30,
  }),
  entry({
    month: "2026-11",
    usageAccount: "source:openrouter_sidecar",
    name: "OpenRouter",
    kind: "source",
    requests: 3,
    costUsd: 0.5,
  }),
];

describe("groupByUsageAccount", () => {
  it("sums each account's months and orders accounts by cost", () => {
    const groups = groupByUsageAccount(DATA);
    expect(groups.map((group) => group.usageAccount)).toEqual([
      "sidecar:claude:c954787e3fa69f28",
      "acc-1",
      "source:openrouter_sidecar",
    ]);
    const codex = groups[1];
    expect(codex.requests).toBe(30);
    expect(codex.errors).toBe(1);
    expect(codex.inputTokens).toBe(3_000);
    expect(codex.costUsd).toBe(12);
    expect(codex.months.map((month) => month.month)).toEqual(["2026-11", "2026-10"]);
  });
});

describe("csvCell", () => {
  it("keeps formula-leading text a label and numbers numeric", () => {
    expect(csvCell("=HYPERLINK(\"x\")")).toBe(`"'=HYPERLINK(""x"")"`);
    expect(csvCell("+1")).toBe("'+1");
    expect(csvCell("-2")).toBe("'-2");
    expect(csvCell("@sum")).toBe("'@sum");
    expect(csvCell("\tcmd")).toBe("'\tcmd");
    expect(csvCell("me@example.com")).toBe("me@example.com");
    expect(csvCell("a,b")).toBe('"a,b"');
    expect(csvCell(-1.5)).toBe("-1.5");
    expect(csvCell(42)).toBe("42");
  });
});

describe("AccountMonthlyTable", () => {
  it("lists every account, sidecar sign-ins included, and expands its months", async () => {
    render(<AccountMonthlyTable data={DATA} />);

    const sidecarRow = screen.getByTestId("account-monthly-row-sidecar:claude:c954787e3fa69f28");
    expect(within(sidecarRow).getByText("first@example.com")).toBeInTheDocument();
    expect(within(sidecarRow).getByText("Sidecar sign-in")).toBeInTheDocument();
    expect(within(sidecarRow).getByText("$30.00")).toBeInTheDocument();
    expect(within(screen.getByTestId("account-monthly-row-source:openrouter_sidecar")).getByText("Sidecar (sign-in unknown)")).toBeInTheDocument();

    expect(screen.queryByTestId("account-monthly-month-acc-1-2026-10")).not.toBeInTheDocument();
    await userEvent.click(within(screen.getByTestId("account-monthly-row-acc-1")).getByRole("button"));
    const october = screen.getByTestId("account-monthly-month-acc-1-2026-10");
    expect(within(october).getByText("$5.00")).toBeInTheDocument();
    expect(screen.getByTestId("account-monthly-month-acc-1-2026-11")).toBeInTheDocument();
  });

  it("shows no-data text when there is no usage", () => {
    render(<AccountMonthlyTable data={[]} />);
    expect(screen.getByText("No usage recorded for the selected range.")).toBeInTheDocument();
  });
});
