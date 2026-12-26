import { useMutationState, type QueryClient, type QueryKey } from "@tanstack/react-query";

import type { AccountSummary } from "@/features/accounts/schemas";

const PAUSE_MUTATION_KEY = ["account-pause"] as const;
export const CODEX_PAUSE_MUTATION_KEY = [...PAUSE_MUTATION_KEY, "codex"] as const;
export const CLAUDE_PAUSE_MUTATION_KEY = [...PAUSE_MUTATION_KEY, "claude"] as const;
export const ACCOUNTS_LIST_QUERY_KEY = ["accounts", "list"] as const;
export const DASHBOARD_OVERVIEW_QUERY_KEY = ["dashboard", "overview"] as const;
const SUMMARY_KEYS = [ACCOUNTS_LIST_QUERY_KEY, DASHBOARD_OVERVIEW_QUERY_KEY];

type PauseEdit =
  | { kind: "codex"; accountId: string; status: string }
  | { kind: "claude"; name: string; paused: boolean };
type CachedSummary = { accounts: AccountSummary[] };

function patchPause<T extends CachedSummary>(data: T, edit: PauseEdit, remember?: (previous: PauseEdit) => void): T {
  const accounts = data.accounts.map((account) => {
    if (edit.kind === "codex") {
      if (account.synthetic || account.accountId !== edit.accountId) return account;
      remember?.({ ...edit, status: account.status });
      return account.status === edit.status ? account : { ...account, status: edit.status };
    }
    if (account.accountId !== "claude-sidecar") return account;
    const auth = account.sidecarAuths.find((row) => row.name === edit.name);
    if (!auth) return account;
    remember?.({ ...edit, paused: auth.paused });
    if (auth.paused === edit.paused) return account;
    return {
      ...account,
      sidecarAuths: account.sidecarAuths.map((row) => row === auth ? { ...row, paused: edit.paused } : row),
    };
  });
  return accounts.some((account, index) => account !== data.accounts[index]) ? { ...data, accounts } : data;
}

type PausePatch = {
  apply: <T extends CachedSummary>(key: QueryKey, data: T) => T;
  finish: (rollback: boolean) => Promise<void>;
};

function cancelAccountSummaryReads(client: QueryClient) {
  return Promise.all(SUMMARY_KEYS.map((queryKey) => client.cancelQueries({ queryKey })));
}

export async function optimisticallySetAccountPause(client: QueryClient, edit: PauseEdit): Promise<PausePatch> {
  await cancelAccountSummaryReads(client);
  const previousByQuery = new Map<string, { key: QueryKey; edit: PauseEdit }>();
  let finished = false;
  const patch: PausePatch = {
    apply: (key, data) => finished ? data : patchPause(data, edit, (previous) => {
      previousByQuery.set(JSON.stringify(key), { key, edit: previous });
    }),
    finish: async (rollback) => {
      // A new timeframe can start an empty-cache read during the write.
      // Invalidation alone would reuse it, even if it read before the write.
      await cancelAccountSummaryReads(client);
      finished = true;
      if (rollback) {
        // Restore only this mutation's field. Another account can have changed
        // since this request started, even in the same response.
        for (const previous of previousByQuery.values()) {
          client.setQueryData<CachedSummary>(previous.key, (data) => data && patchPause(data, previous.edit));
        }
      }
      previousByQuery.clear();
    },
  };
  for (const queryKey of SUMMARY_KEYS) {
    for (const [key, data] of client.getQueriesData<CachedSummary>({ queryKey })) {
      if (data) client.setQueryData(key, patch.apply(key, data));
    }
  }
  return patch;
}

export function preservePendingAccountPauses<T extends CachedSummary>(client: QueryClient, key: QueryKey, data: T): T {
  // A focus refresh or another mutation's invalidation can start after the
  // initial cancellation. Keep pending edits when these newer reads finish.
  for (const mutation of client.getMutationCache().findAll({ mutationKey: PAUSE_MUTATION_KEY, status: "pending" })) {
    const patch = mutation.state.context as PausePatch | undefined;
    if (patch) data = patch.apply(key, data);
  }
  return data;
}

export function usePendingCodexPauses() {
  return useMutationState({
    filters: { mutationKey: CODEX_PAUSE_MUTATION_KEY, status: "pending" },
    select: (mutation) => mutation.state.variables as string,
  });
}

export function usePendingClaudePauses() {
  return useMutationState({
    filters: { mutationKey: CLAUDE_PAUSE_MUTATION_KEY, status: "pending" },
    select: (mutation) => mutation.state.variables as { name: string; paused: boolean },
  });
}
