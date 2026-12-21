# #1815 A feature can be turned on for admins and chosen people only

The issue is the spec: https://github.com/Past-Lives-Makerspace/plfog/issues/1815. Two parts, one PR each.

## Part 1: the state, chosen people, per visitor context, page gate, Manage Features
1. `FeatureState` gains "Admins and chosen people"; a `FeatureAccess` table (member, feature key, granted by, created) with a unique pair; one migration.
2. One decision function, "does this visitor have this feature", used by the sidebar context, the help card and the page gate.
3. `Feature` names the URL names it owns; one gate refuses them in the new state through the existing not allowed and sign in paths.
4. Manage Features: the state option, member search to add, confirmed Remove.
5. Per visitor callers move to the decision function; `is_on()`, My Tab billing and the kiosk keep the site wide state.

## Part 2: the admin API
6. `/api/v1/features/`: list with state and chosen people, set state, add and remove a person; `IsFogAdmin`, same code as the form; API docs.

The PR that closes the ticket deletes this plan.
