---
name: release
description: Cut a hop release — pick the semver bump from the unreleased commits and trigger the GitHub release workflow. Use when asked to release, cut a release, publish a version, or tag a new version.
---

# Cut a release

Releases go through `.github/workflows/release.yml`. It tags `main`, pushes the tag, and creates a GitHub release with generated notes. The package version comes from the tag, so no file needs editing.

## 1. Preconditions

```
git fetch --tags
git status -sb                 # main, clean, in sync with origin/main
gh run list --branch main --workflow ci.yml --limit 1   # latest CI run on HEAD is green
```

If local `main` is ahead of origin or CI on HEAD is not green, stop and tell the user.

## 2. Decide the bump

```
latest=$(git tag --list 'v*' --sort=-v:refname | head -n1)
git log --oneline "$latest"..origin/main
git diff --stat "$latest"..origin/main
```

Read the actual diffs, not only the commit subjects. Classify each change:

- **patch**: only bug fixes. Behavior that was meant to work now does. Docs, tests, refactors, and CI changes don't add anything by themselves.
- **minor**: at least one new feature: a new command, flag, config key, or capability. Existing configs and usage keep working as before.
- **major**: an existing behavior changed or was removed in a way users must adapt to: a renamed or removed command, flag, or config key, a changed default, or changed semantics of existing config.

The highest category present wins. If nothing user-facing changed (docs/tests/CI only), tell the user and don't release.

## 3. Draft release notes

A short markdown list of the user-facing changes, most important first. One line each, written for someone running hop, not for its developers. Leave out internal changes (docs, tests, refactors, CI). Group under `**Breaking**`, `**Features**`, and `**Fixes**`, skipping empty groups. Each breaking item says what users must change.

```markdown
**Breaking**
- The bridge socket moved to `$XDG_RUNTIME_DIR/hop/bridge/api.sock`; update compose mounts and `--socket` / `ssh -R` paths in `prepare`.

**Features**
- Windows take an `env` table, exported inside the backend before the shell starts.
```

## 4. Preview and wait for approval

Never trigger the workflow before the user approves. Show them:

- the next version, e.g. `v0.1.3 → v0.2.0 (minor)`
- the commits going in, each tagged fix / feature / breaking / internal
- one line on why that bump, naming the commit(s) that decided it
- for major: the breaking changes and what users must adapt
- the release notes, verbatim

Then stop and wait. If the user picks a different bump or version, or edits the notes, use theirs.

## 5. Trigger

```
gh workflow run release.yml -f bump=<patch|minor|major> -f notes="$notes"    # or -f version=X.Y.Z if the user chose one
```

Then watch it and report the new tag and release URL:

```
gh run list --workflow release.yml --limit 1
gh run watch <run-id> --exit-status
gh release view --json tagName,url
```

In the report, list the commits in the release and give one line on why you picked that bump.
