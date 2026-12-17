import type { UsageAccountKind, UsageAccountMonthlyEntry } from "./schemas";

export type AccountMonthlyMeasures = Pick<
  UsageAccountMonthlyEntry,
  "requests" | "errors" | "inputTokens" | "cachedInputTokens" | "outputTokens" | "reasoningTokens" | "costUsd"
>;

export type AccountMonthlyGroup = AccountMonthlyMeasures & {
  usageAccount: string;
  name: string;
  kind: UsageAccountKind;
  months: UsageAccountMonthlyEntry[];
};

function emptyMeasures(): AccountMonthlyMeasures {
  return {
    requests: 0,
    errors: 0,
    inputTokens: 0,
    cachedInputTokens: 0,
    outputTokens: 0,
    reasoningTokens: 0,
    costUsd: 0,
  };
}

/** One group per usage account with its range totals and its months, newest
 * month first; groups are ordered by cost, then requests. */
export function groupByUsageAccount(data: UsageAccountMonthlyEntry[]): AccountMonthlyGroup[] {
  const groups = new Map<string, AccountMonthlyGroup>();
  for (const row of data) {
    let group = groups.get(row.usageAccount);
    if (!group) {
      group = { usageAccount: row.usageAccount, name: row.name, kind: row.kind, months: [], ...emptyMeasures() };
      groups.set(row.usageAccount, group);
    }
    group.months.push(row);
    group.requests += row.requests;
    group.errors += row.errors;
    group.inputTokens += row.inputTokens;
    group.cachedInputTokens += row.cachedInputTokens;
    group.outputTokens += row.outputTokens;
    group.reasoningTokens += row.reasoningTokens;
    group.costUsd += row.costUsd;
  }
  for (const group of groups.values()) {
    group.months.sort((left, right) => right.month.localeCompare(left.month));
  }
  return [...groups.values()].sort(
    (left, right) => right.costUsd - left.costUsd || right.requests - left.requests || left.name.localeCompare(right.name),
  );
}

const FORMULA_PREFIX = /^[=+\-@\t\r]/;

/** One CSV cell. Text that a spreadsheet would read as a formula (a leading
 * `=`, `+`, `-`, `@`, tab or carriage return) gets a leading apostrophe so it
 * stays a label; numbers stay numeric. Then the usual quoting applies. */
export function csvCell(value: string | number): string {
  const text = typeof value === "number" ? String(value) : FORMULA_PREFIX.test(value) ? `'${value}` : value;
  return /[",\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}
