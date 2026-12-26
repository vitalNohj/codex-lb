import { DASHBOARD_OVERVIEW_QUERY_KEY, preservePendingAccountPauses } from "@/features/accounts/pause-cache";
import { isSnapshotWarming } from "@/schemas/read-snapshot";
import { keepPreviousData, useQuery } from "@tanstack/react-query";

import {
  getDashboardOverview,
  getDashboardProjections,
  getDashboardRequestActivity,
} from "@/features/dashboard/api";
import {
  DEFAULT_OVERVIEW_TIMEFRAME,
  type OverviewTimeframe,
} from "@/features/dashboard/schemas";
import { getBrowserReportsTimeZone } from "@/features/reports/date";

export function useDashboard(timeframe: OverviewTimeframe = DEFAULT_OVERVIEW_TIMEFRAME) {
  return useQuery({
    queryKey: [...DASHBOARD_OVERVIEW_QUERY_KEY, timeframe],
    queryFn: async ({ client, queryKey, signal }) => {
      const data = await getDashboardOverview({ timeframe });
      return signal.aborted ? data : preservePendingAccountPauses(client, queryKey, data);
    },
    // No timed refresh: the page polls only until its first snapshot is ready.
    refetchInterval: (query) => isSnapshotWarming(query.state.error) ? 2_000 : false,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: false,
    retry: (count, error) => !isSnapshotWarming(error) && count < 3,
    // Switching timeframe keeps the current overview on screen (with the
    // refresh spinner) instead of dropping back to the full-page skeleton.
    placeholderData: keepPreviousData,
  });
}

export function useDashboardProjections(enabled = true) {
  return useQuery({
    queryKey: ["dashboard", "projections"],
    queryFn: getDashboardProjections,
    enabled,
    refetchInterval: (query) => isSnapshotWarming(query.state.error) ? 2_000 : false,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: false,
    retry: (count, error) => !isSnapshotWarming(error) && count < 3,
  });
}

export function useDashboardRequestActivity(
  enabled = false,
  timeZone = getBrowserReportsTimeZone() ?? "UTC",
) {
  return useQuery({
    queryKey: ["dashboard", "request-activity", timeZone],
    queryFn: () => getDashboardRequestActivity({ timezone: timeZone }),
    enabled,
    refetchInterval: 60_000,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
  });
}
