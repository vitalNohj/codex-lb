## 1. Reproduce and correct selection

- [x] Reproduce both false policy conflicts via native `/v1/responses` smart admission.
- [x] Recheck one invalidated policy rejection without accepting an invalidated reload.
- [x] Preserve owner policy when account availability is empty and do not retire the bridge owner on that failure.
- [x] Correlate policy rejections at selection. Do not hold a confirmed policy refusal as transient drain.

## 2. Verify safety boundaries

- [x] Cover real account, catalog and tier scopes, explicit pin, and no owner match.
- [x] Confirm the existing verified full-resend and after-output contracts.
