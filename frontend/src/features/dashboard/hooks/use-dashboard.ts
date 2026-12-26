import { queryOptions, useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { DASHBOARD_OVERVIEW_QUERY_KEY, preservePendingAccountPauses } from "@/features/accounts/pause-cache";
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
import { isSnapshotWarming } from "@/schemas/read-snapshot";

function overviewQueryOptions(timeframe: OverviewTimeframe) {
  return queryOptions({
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
  });
}

export function useDashboard(timeframe: OverviewTimeframe = DEFAULT_OVERVIEW_TIMEFRAME) {
  const [lastReadyTimeframe, setLastReadyTimeframe] = useState<OverviewTimeframe>();
  const switchingTimeframe = lastReadyTimeframe !== undefined && lastReadyTimeframe !== timeframe;
  // Observe the previous cache entry without fetching it. A frozen placeholder
  // would miss pause edits and rollbacks while the new timeframe is loading.
  const previous = useQuery({
    ...overviewQueryOptions(lastReadyTimeframe ?? timeframe),
    enabled: false,
    subscribed: switchingTimeframe,
  });
  const overview = useQuery({
    ...overviewQueryOptions(timeframe),
    placeholderData: switchingTimeframe ? previous.data : undefined,
  });
  if (overview.data && !overview.isPlaceholderData && lastReadyTimeframe !== timeframe) {
    setLastReadyTimeframe(timeframe);
  }
  return overview;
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
