## ADDED Requirements

### Requirement: Required-owner policy rejection uses a coherent selection snapshot

When a selection read rejects a required owner with `continuity_owner_policy_conflict` and crosses a cache invalidation, the selector MUST recheck once without changing the filtering policy. It MUST fail closed if that recheck also crosses an invalidation.

#### Scenario: The catalog admits the owner before the rejected read finishes

- **GIVEN** the first selection read excludes the required owner under an older catalog
- **WHEN** a catalog refresh invalidates that read and the new catalog admits the owner
- **THEN** the selector checks the new snapshot and can return only the required owner

#### Scenario: A second invalidation crosses the recheck

- **GIVEN** a required-owner policy rejection crossed one invalidation and was rechecked
- **WHEN** a second invalidation crosses the recheck
- **THEN** the selector fails closed without further policy rechecks
- **AND** the rejection event reports `selection_snapshot_changed`

### Requirement: Required-owner policy refusals are diagnostic, not drain holds

A policy rejection MUST NOT enter the transient owner-drain hold. The selector MUST log the outer request ID and an allowlisted exclusion reason on final policy rejection. It MUST NOT include account or key identities, model values, or request content in that event.

#### Scenario: An unchanged model, tier, key scope, or pin excludes the owner

- **WHEN** a stable selection snapshot excludes the required owner under the applicable model, tier, key scope, or explicit account pin
- **THEN** selection fails closed with the existing policy result and without a transient owner-drain hold
- **AND** the rejection event identifies the applicable predicate without logging the owner or key

### Requirement: Account availability does not erase required-owner eligibility

The selector MUST preserve the ownership candidates that satisfy the selection policy when all accounts within scope are administratively unavailable. It MUST distinguish an existing policy-eligible owner in an empty routing pool from an owner excluded by policy.

#### Scenario: An eligible owner cannot route and no peer can route

- **GIVEN** an existing required owner matches the key scope, model and service tier
- **WHEN** all accounts in scope are paused or deactivated
- **THEN** selection reports owner unavailability, not a policy conflict
