## Context

The overview is a prepared analytical snapshot, while the normal account row and CLIProxyAPI quota snapshot already contain the committed pause state. Invalidating the browser query alone cannot close that gap.

## Decisions

- Patch only the pause-related fields of existing rows in the copied overview. Select the normal account statuses in one read and, when sign-ins are present, read the stored quota state in one settings read. Use the same CLIProxyAPI sign-in status mapping as the accounts list, including rate-limit holds. Keep the redaction step and all prepared usage and totals.
- Cancel outstanding account-summary fetches, then patch the matching row in the accounts list and every cached overview. Keep a per-row rollback for each cached result, not an entire old response. Track pending writes by account identity across views so switching the view does not re-enable the same operation. Revalidate after settlement.

## Non-Goals

Do not recollect the overview in a request, change the refresh schedule, call CLIProxyAPI from the overview, or change which accounts are eligible for routing.
