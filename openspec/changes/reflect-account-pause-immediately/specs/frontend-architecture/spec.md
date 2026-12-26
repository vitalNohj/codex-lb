## ADDED Requirements

### Requirement: Immediate account Pause and Resume feedback

The Dashboard and Accounts views SHALL update the selected account or CLIProxyAPI sign-in's cached pause state as soon as the operator clicks Pause or Resume. The control SHALL disable only that account's Pause or Resume action while its request is pending, including in another view of the same account. On failure the browser SHALL restore that account's prior state and show an error. It SHALL cancel in-flight account-summary reads again after the write settles before revalidating the affected cache. A read started before settlement SHALL NOT become the revalidated result.

#### Scenario: One click changes the action

- **WHEN** an operator clicks Pause or Resume for an account
- **THEN** its status and inverse action appear without waiting for a response or a reload
- **AND** the inverse action cannot be submitted while that account's write is pending
- **AND** actions for other accounts remain available
- **AND** the visible row reflects the edit even when the next dashboard timeframe is still loading

#### Scenario: A pause or resume request fails

- **WHEN** a pause or resume request fails
- **THEN** the affected account returns to its prior action and state and the operator sees an error
- **AND** a change to a different account is not reverted
