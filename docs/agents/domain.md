# Domain Docs

How to use this repo's domain documentation.

## Before exploring, read these

- **`CONTEXT.md`** at the repo root: the glossary. Each term carries an `_Avoid_` line naming the synonyms this project does not use.
- **`docs/adr/`**: read the ADRs that touch the area you're about to work in.
- Each Django app's own `AGENTS.md`, where it has one, carries that app's detail; `CODEBASE_INDEX.md` is the map.

## Use the glossary's vocabulary

When your output names a domain concept (in an issue title, a refactor proposal, a hypothesis, a test name), use the term as defined in `CONTEXT.md`. Don't drift to synonyms the glossary explicitly avoids.

If the concept you need isn't in the glossary yet, that's a signal: either you're inventing language the project doesn't use (reconsider) or there's a real gap (note it in the issue or PR).

## Flag ADR conflicts

If your output contradicts an existing ADR, surface it explicitly rather than silently overriding:

> _Contradicts ADR-0002 (date-stamped recurring-class slugs), but worth reopening because…_
