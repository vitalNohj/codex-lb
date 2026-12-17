import { Fragment, useMemo, useState } from "react";
import { ChevronDown, ChevronRight, Download } from "lucide-react";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { usePrivacyStore } from "@/hooks/use-privacy";
import { groupByUsageAccount, type AccountMonthlyMeasures } from "../account-monthly";
import type { UsageAccountKind, UsageAccountMonthlyEntry } from "../schemas";
import { formatCurrency } from "@/utils/formatters";

export type AccountMonthlyTableProps = {
  data: UsageAccountMonthlyEntry[];
};

function formatTokens(v: number): string {
  if (v >= 1_000_000_000) return `${(v / 1_000_000_000).toFixed(1)}B`;
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(0)}K`;
  return String(v);
}

function kindLabel(kind: UsageAccountKind, t: TFunction): string {
  return t(`reports.accountMonthly.kinds.${kind}`);
}

export function AccountMonthlyTable({ data }: AccountMonthlyTableProps) {
  const { t } = useTranslation();
  const blurred = usePrivacyStore((s) => s.blurred);
  const groups = useMemo(() => groupByUsageAccount(data), [data]);
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set());

  const toggle = (usageAccount: string) => {
    setExpanded((current) => {
      const next = new Set(current);
      if (next.has(usageAccount)) next.delete(usageAccount);
      else next.add(usageAccount);
      return next;
    });
  };

  return (
    <div className="rounded-xl border bg-card p-5" data-testid="account-monthly-table">
      <div className="mb-3 flex items-center justify-between gap-3">
        <div className="min-w-0">
          <div className="text-sm font-semibold text-foreground">{t("reports.accountMonthly.title")}</div>
          <p className="mt-0.5 text-xs text-muted-foreground">{t("reports.accountMonthly.description")}</p>
        </div>
        <Button
          variant="outline"
          size="sm"
          className="h-7 shrink-0 gap-1 text-xs"
          disabled={data.length === 0}
          onClick={() => exportCSV(data, t)}
        >
          <Download className="h-3 w-3" />
          {t("reports.dailyBreakdown.csv")}
        </Button>
      </div>
      {groups.length === 0 ? (
        <p className="py-6 text-center text-xs text-muted-foreground">{t("reports.charts.emptyDescription")}</p>
      ) : (
        <div className="max-h-[28rem] overflow-x-auto overflow-y-auto">
          <table className="w-full min-w-[860px] text-xs">
            <thead className="sticky top-0 z-10 bg-card">
              <tr className="border-b text-left text-muted-foreground">
                <th className="pb-2 pr-4 font-medium">{t("reports.accountMonthly.columns.account")}</th>
                <th className="pb-2 pr-4 text-right font-medium">{t("reports.dailyBreakdown.columns.reqs")}</th>
                <th className="pb-2 pr-4 text-right font-medium">{t("reports.dailyBreakdown.columns.errors")}</th>
                <th className="pb-2 pr-4 text-right font-medium">{t("reports.dailyBreakdown.columns.inputTokens")}</th>
                <th className="pb-2 pr-4 text-right font-medium">{t("reports.dailyBreakdown.columns.outputTokens")}</th>
                <th className="pb-2 pr-4 text-right font-medium">{t("reports.dailyBreakdown.columns.reasoningTokens")}</th>
                <th className="pb-2 text-right font-medium">{t("reports.dailyBreakdown.columns.cost")}</th>
              </tr>
            </thead>
            <tbody>
              {groups.map((group) => {
                const isOpen = expanded.has(group.usageAccount);
                const Chevron = isOpen ? ChevronDown : ChevronRight;
                return (
                  <Fragment key={group.usageAccount}>
                    <tr
                      data-testid={`account-monthly-row-${group.usageAccount}`}
                      className="border-b border-border/50"
                    >
                      <td className="py-2.5 pr-4">
                        <button
                          type="button"
                          className="flex min-w-0 items-center gap-1.5 text-left"
                          aria-expanded={isOpen}
                          aria-label={t("reports.accountMonthly.toggleAria", { account: group.name })}
                          onClick={() => toggle(group.usageAccount)}
                        >
                          <Chevron className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                          <span className="min-w-0">
                            <span
                              className={`block truncate font-medium text-foreground ${blurred && group.kind !== "source" && group.kind !== "unattributed" ? "privacy-blur" : ""}`}
                            >
                              {group.name}
                            </span>
                            <span className="block truncate text-[11px] text-muted-foreground">
                              {kindLabel(group.kind, t)}
                            </span>
                          </span>
                        </button>
                      </td>
                      <MeasureCells measures={group} />
                    </tr>
                    {isOpen
                      ? group.months.map((month) => (
                          <tr
                            key={`${group.usageAccount}-${month.month}`}
                            data-testid={`account-monthly-month-${group.usageAccount}-${month.month}`}
                            className="border-b border-border/30 bg-muted/20"
                          >
                            <td className="py-2 pl-6 pr-4 text-muted-foreground">{month.month}</td>
                            <MeasureCells measures={month} />
                          </tr>
                        ))
                      : null}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function MeasureCells({ measures }: { measures: AccountMonthlyMeasures }) {
  return (
    <>
      <td className="py-2 pr-4 text-right tabular-nums text-foreground">{measures.requests.toLocaleString()}</td>
      <td className="py-2 pr-4 text-right tabular-nums text-foreground">{measures.errors.toLocaleString()}</td>
      <td className="py-2 pr-4 text-right tabular-nums text-foreground">
        <span>{formatTokens(measures.inputTokens)}</span>{" "}
        <span className="text-[11px] text-muted-foreground">({formatTokens(measures.cachedInputTokens)})</span>
      </td>
      <td className="py-2 pr-4 text-right tabular-nums text-foreground">{formatTokens(measures.outputTokens)}</td>
      <td className="py-2 pr-4 text-right tabular-nums text-foreground">{formatTokens(measures.reasoningTokens)}</td>
      <td className="py-2 text-right font-medium tabular-nums text-emerald-600 dark:text-emerald-400">
        {formatCurrency(measures.costUsd)}
      </td>
    </>
  );
}

function csvCell(value: string | number): string {
  const text = String(value);
  return /[",\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

function exportCSV(rows: UsageAccountMonthlyEntry[], t: TFunction) {
  const headers = [
    t("reports.accountMonthly.csvColumns.month"),
    t("reports.accountMonthly.csvColumns.account"),
    t("reports.accountMonthly.csvColumns.usageAccount"),
    t("reports.accountMonthly.csvColumns.kind"),
    t("reports.dailyBreakdown.csvColumns.requests"),
    t("reports.dailyBreakdown.csvColumns.errors"),
    t("reports.dailyBreakdown.csvColumns.inputTokens"),
    t("reports.dailyBreakdown.csvColumns.cachedTokens"),
    t("reports.dailyBreakdown.csvColumns.outputTokens"),
    t("reports.dailyBreakdown.csvColumns.reasoningTokens"),
    t("reports.dailyBreakdown.csvColumns.costUsd"),
  ];
  const sorted = [...rows].sort(
    (left, right) => left.month.localeCompare(right.month) || left.name.localeCompare(right.name),
  );
  const lines = sorted.map((row) =>
    [
      row.month,
      row.name,
      row.usageAccount,
      row.kind,
      row.requests,
      row.errors,
      row.inputTokens,
      row.cachedInputTokens,
      row.outputTokens,
      row.reasoningTokens,
      row.costUsd.toFixed(4),
    ]
      .map(csvCell)
      .join(","),
  );
  const csv = [headers.map(csvCell).join(","), ...lines].join("\n");
  const blob = new Blob([csv], { type: "text/csv" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = "usage-by-account-per-month.csv";
  anchor.click();
  URL.revokeObjectURL(url);
}
