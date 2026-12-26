import { queryOptions } from "@tanstack/react-query";

import { listAccounts } from "@/features/accounts/api";
import { ACCOUNTS_LIST_QUERY_KEY, preservePendingAccountPauses } from "@/features/accounts/pause-cache";

export const accountsListQueryOptions = queryOptions({
  queryKey: ACCOUNTS_LIST_QUERY_KEY,
  queryFn: async ({ client, queryKey, signal }) => {
    const data = await listAccounts();
    return signal.aborted ? data : preservePendingAccountPauses(client, queryKey, data);
  },
});
