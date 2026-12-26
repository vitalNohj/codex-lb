## ADDED Requirements

### Requirement: Current pause state in the prepared dashboard overview

The dashboard overview SHALL use the current account row for a normal account's pause state and the stored CLIProxyAPI quota state for a sign-in's pause state. The reader SHALL update only pause-related fields on prepared rows, including the current status when an account is no longer paused or when Resume reactivates a deactivated account. It SHALL use at most one accounts query and one settings read for the overlay, without contacting a provider or recalculating analytical data.

#### Scenario: The prepared overview predates an account pause or resume

- **GIVEN** a prepared overview contains a normal account or a CLIProxyAPI sign-in
- **WHEN** an operator successfully pauses or resumes that account and requests the overview before the next preparation
- **THEN** the account or sign-in reflects the committed pause state
- **AND** the prepared usage, totals, and generation do not change
- **AND** the overview still applies identity redaction for read-only viewers
