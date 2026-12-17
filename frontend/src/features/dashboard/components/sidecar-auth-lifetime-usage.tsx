import { useTranslation } from "react-i18next";
import type { SidecarAuthAccount } from "@/features/accounts/schemas";
import { cn } from "@/lib/utils";
import { formatCompactNumber, formatCurrency } from "@/utils/formatters";

/** One sidecar sign-in's lifetime usage (requests, tokens, cost), from its
 * own usage account. Renders nothing while the sign-in has no usage. */
export function SidecarAuthLifetimeUsage({
  auth,
  className,
}: {
  auth: Pick<SidecarAuthAccount, "requestUsage">;
  className?: string;
}) {
  const { t } = useTranslation();
  const usage = auth.requestUsage;
  if (!usage || usage.requestCount <= 0) {
    return null;
  }
  return (
    <p
      data-testid="sidecar-auth-lifetime-usage"
      className={cn("flex items-center justify-between gap-2 text-[11px] text-muted-foreground", className)}
    >
      <span>{t("dashboard.sidecarAuth.lifetimeUsage")}</span>
      <span className="truncate font-medium tabular-nums text-foreground">
        {t("dashboard.sidecarAuth.lifetimeUsageValue", {
          requests: formatCompactNumber(usage.requestCount),
          tokens: formatCompactNumber(usage.totalTokens),
          cost: formatCurrency(usage.totalCostUsd),
        })}
      </span>
    </p>
  );
}
