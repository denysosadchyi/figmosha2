# Git Convention

Adapted from the CarVibe iOS convention. Applies to every change in this repo, by people and agents.

## Branch Model

- `master`: always releasable. Every release is a `vX.Y.Z` tag on it, and the bridge's self-update
  fast-forwards users' clones along it (see `AGENTS.md` → Releasing), so nothing half-done lands here.
- short-lived branches: branch from `master`, merge back through a PR, delete after merge.
- `upstream` remote (`denysosadchyi/figmosha2`): the original project. Bring its changes in on a
  `chore/sync-upstream` branch, never by pushing to `master` directly.

There is no `develop` branch: releases and self-update both ride on `master`, and a second
integration branch would only delay what users receive.

## Branch Naming

```text
<type>/<ticket-id>-<short-description>
<type>/<short-description>            # no ticket
```

Allowed branch types:

- `feat/` for user-facing features (bridge, CLI, helpers, plugin, chat)
- `fix/` for bugs
- `refactor/` for restructuring without behavior changes
- `chore/` for maintenance, dependencies, config, upstream syncs
- `docs/` for documentation
- `ci/` for CI/CD changes
- `test/` for tests
- `perf/` for performance work
- `release/` for release preparation
- `hotfix/` for urgent production fixes
- `experiment/` for disposable spikes

Rules:

- lowercase only
- hyphenate words
- keep names under 50 characters when practical

Examples: `feat/batch-exec-endpoint`, `fix/queue-timeout-504`, `chore/sync-upstream`.

## Commit Convention

Use Conventional Commits:

```text
<type>(<scope>): <subject>
```

Allowed commit types: `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `chore`, `ci`, `revert`.

Suggested scopes: `bridge`, `cli`, `plugin`, `chat`, `helpers`, `tests`, `release`, `deps`.

Subject rules:

- imperative mood: `add`, not `added`
- lowercase first letter
- no trailing period
- max 72 characters for the first line

No attribution trailers: no `Co-Authored-By`, `Signed-off-by` or "Generated with ..." lines in commit
messages, PR titles or PR bodies.

Examples:

```text
feat(helpers): add h.bindAll for bulk variable binding
fix(bridge): release the file lock when a queued caller hangs up
docs: add git convention
chore(release): 2.7.0
```

## Pull Requests

- Open PRs into `master`.
- Use a PR title that follows the commit convention.
- Keep PRs reviewable. Split large work into stacked branches.
- `pytest -q` passes before merge (CI runs it on every PR).
- A user-facing change also needs its line under `## [Unreleased]` in `CHANGELOG.md`.

## Releasing

Unchanged from `AGENTS.md` → Releasing, with the commit message `chore(release): x.y.z`. Release from
`master` after the feature or fix PRs are merged; docs-only or test-only changes need no release.

## Git Hooks

`tools/pre-commit` bumps `PLUGIN_VERSION` whenever `plugin/code.js` or `plugin/ui.html` is committed.
Enable it once per clone:

```bash
git config core.hooksPath tools
```
