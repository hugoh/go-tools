# go-tools

Shared tooling for [hugoh](https://github.com/hugoh)'s Go project repositories (`hrd`, `upd`, `tmhi-cli`, `tmhi-gateway`, `cellular-signal`, ...). Contains a Copier template for config files that don't support remote extends, reusable GitHub Actions workflows, and a Renovate config preset — things that would otherwise be copied into every repo.

---

## Copier template

Templates the config files every Go repo carries: `.golangci.yml`, `.testcoverage.yml`, `cog.toml`, `biome.json`, `hk.pkl`, `.jscpd.json`, `.markdownlint.json`, `.renovaterc.json`, `.github/workflows/ci.yml`, `.github/workflows/semantic-pr.yml`, and the `mise-tasks/` directory (mise [file tasks](https://mise.jdx.dev/tasks/#file-tasks): lint, test, build, ci, etc).

`mise.toml` is templated too, and — like `hk.pkl` — is re-rendered on every `copier update`; it's not `_skip_if_exists`'d. `go-renovaterc.json` disables Renovate's `mise` manager for `mise.toml` in consumer repos so the two don't race to bump the same tool versions (see `hk.pkl`'s note below for the same pattern). mise automatically merges the `mise-tasks/` scripts in as tasks regardless of what's in `mise.toml`.

The Go toolchain version is the one exception: it lives in `.config/mise/conf.d/go.toml` (which mise merges in automatically), seeded once from the template and then `_skip_if_exists`'d, so Copier never re-renders it. Renovate owns it there directly. For repos that ship a binary (`has_goreleaser`), the generated `.renovaterc.json` extends `presets/binary`, which tags those bumps `fix`, so a Go version bump cuts its own patch release in the consumer repo — independent of go-tools' release cadence and not bundled with unrelated `mise.toml` tool bumps that only fan out via `copier update`. Go patch bumps also skip the monthly window and get a 1-day soak, since they're mostly stdlib security fixes — this replaces a `govulncheck` gate. Pure libraries extend the empty `presets/library` instead: the bump stays a `chore` and cuts no release, since nothing they ship changes.

A repo that needs a tool only in CI (not in the shared template, and not for local dev) can commit its own `mise.ci.toml` — a mise [environment-specific config file](https://mise.jdx.dev/configuration.html) that mise merges in automatically when `MISE_ENV=ci` is set, which the reusable workflows below that run the repo's own tasks (`go-ci.yml`, `go-release.yml`, and `pages-build.yml` from `gh-workflows`) always set. `go-hk.yml` doesn't, so `mise.ci.toml` tools aren't available to `hk check`. `mise.ci.toml` is **not** Copier-managed — it's hand-maintained per repo, and `go-renovaterc.json` has an explicit `packageRule` keeping Renovate's `mise` manager enabled for it (unlike `mise.toml`) so its pins stay current on their own.

### Bootstrapping a brand-new repo

1. `go mod init`, write the code, `git init` — the parts this template doesn't (and shouldn't) own.

2. Run Copier via `uvx`:

   ```sh
   uvx copier copy https://github.com/hugoh/go-tools.git .
   ```

   Answer the prompts (`has_test_int`, `has_gen`, `coverage_total`, the `golangci_*` lists, etc). This generates every file above, including a starter `mise.toml` (which already pins `copier`, so it's mise-managed from here on), plus `.copier-answers.yml` to track the template going forward.

3. Push to GitHub. If `has_homebrew_cask` is set, add the repo to `TAP_GITHUB_TOKEN`'s targets (`~/Code/iac/github/repo-admin.sh secrets edit`, then `secrets sync`) — `go-release.yml` needs it to publish the Homebrew cask. For nfpm projects, `go-release.yml` also pushes each release's `.deb` and `.rpm` to the project's own Cloudsmith repo `hugoh-oss/<project_name>` (needs a `CLOUDSMITH_API_KEY` secret, and the repo must exist: create it with `cloudsmith repos create` and list it in `locals.projects` in `~/Code/iac/cloudsmith/repos.tf`; the release then prunes all but the newest 2 versions per format) so users can `apt install` / `dnf install` it. The same install steps are rendered into `INSTALL.md` (managed, never hand-edited, so no `copier update` conflicts); link to it from the repo's README instead of duplicating them. Confirm Renovate is enabled (it'll pick up `.renovaterc.json` automatically). Renovate will also detect `.copier-answers.yml` and create template update PRs automatically going forward.

4. `mise install && hk install && mise run ci` locally to confirm everything's green before the first push.

5. Once the first PR's checks have run, `~/Code/iac/github/repo-admin.sh sync <repo>` — branch protection, merge settings, features, security. Protection sync reads the required checks from a PR's check runs, so running it before any PR exists would require nothing. The required check it finds is `ci-gate` (see [The `ci-gate` job](#the-ci-gate-job)), plus `semantic-pr`.

### The `ci-gate` job

`ci.yml` ends its checks with a `ci-gate` job ([`re-actors/alls-green`](https://github.com/re-actors/alls-green) over `needs: [hk, goci]`, plus `site` with `has_pages`). It is the one required status check, and `pages` and `release` wait on it alone, so nothing is tagged, published or deployed from a commit whose checks did not all pass. Protection sync requires `ci-gate` in place of the jobs it lists (`hk / ...`, `goci / ...`, `site / ...`).

With `has_pages`, the site is built before the gate and deployed after it: `site` ([`pages-build.yml`](https://github.com/hugoh/gh-workflows/blob/main/.github/workflows/pages-build.yml)) runs `mise run pages-build` on every run, PRs included, so a broken site blocks the merge; `pages` ([`pages-deploy.yml`](https://github.com/hugoh/gh-workflows/blob/main/.github/workflows/pages-deploy.yml)) then publishes what `site` built, on a push to `main` only.

A job added to `ci.yml` by hand that must pass before merging or releasing goes in `ci-gate`'s `needs` — but `copier update` re-renders `ci.yml`, so prefer a separate hand-maintained workflow for repo-specific jobs, with its own required check (compat workflows such as `go-tool-compat.yml` work this way and do not block releases).

### Keeping a repo up to date

Template updates are handled by **Renovate's built-in copier manager**. When a new version of `go-tools` is tagged, Renovate detects the outdated `_commit` in `.copier-answers.yml`, runs `copier update`, and opens a PR on the weekly window (Thursday 5pm to Saturday 5am), with the 1-day first-party soak, and automerges it.

`copier.yml` pins `_src_path` to the full `https://github.com/hugoh/go-tools.git` URL, which gets force-written into every consumer's `.copier-answers.yml` regardless of how `copier copy`/`copier update` was actually invoked. This works around a Renovate limitation: its copier manager passes `_src_path` straight to git as a remote, so Copier's `gh:owner/repo` shorthand (which Copier itself expands internally, but records unexpanded in `.copier-answers.yml`) isn't resolvable and silently breaks update detection ([renovatebot/renovate#39938](https://github.com/renovatebot/renovate/issues/39938) tracks adding `gh:`/`gl:` support upstream). Because of this pin, bootstrapping with `gh:hugoh/go-tools` (as shown above) is safe — the recorded source is corrected regardless.

The self-referential `hugoh/go-tools/...@<sha>` pins in `ci.yml` (`go-hk.yml`, `go-ci.yml`, `go-release.yml`) and the `hugoh/gh-workflows/...@<sha>` pins in `semantic-pr.yml` and `ci.yml` (`has_pages` only) and the `re-actors/alls-green@<sha>` pin of the `ci-gate` job are managed exclusively by `copier update` — `go-renovaterc.json` disables Renovate's `github-actions` manager for them in those files to prevent merge conflicts. The `semantic-pr.yml` pin is kept current in go-tools itself (the template file `template/.github/workflows/semantic-pr.yml.jinja` is scanned by Renovate) and reaches consumers with the next release; the `alls-green` and `gh-workflows` pins in `template/.github/workflows/ci.yml.jinja` are kept current the same way through regex managers in go-tools' own `.renovaterc.json`. Renovate manages every other action pin fleet-wide as usual.

`semantic-pr.yml` and `ci.yml`'s pages jobs call `hugoh/gh-workflows` directly rather than through a go-tools wrapper workflow: every extra `uses:` hop adds a segment to the check name (`semantic-pr / semantic-pr` → `semantic-pr / semantic-pr / semantic-pr`), which would no longer match the required status check in consumers' branch protection. `render-check` fails if a go-tools reusable workflow forwards to another reusable workflow.

The `hk-config` and `jdx/hk` pins in `hk.pkl` and `mise.toml` follow the same rule: consumer repos' copies are Copier outputs, re-rendered on every `copier update`, so they must only change via that same template-update PR — never via a direct in-place edit that would then conflict with the next `copier update`'s merge. `go-renovaterc.json` picks up `hugoh/hk-config`'s Renovate custom managers through `renovate-config`'s `presets/base`, so `presets/copier-owned-files` (which consumer repos also extend) disables them for `hk.pkl` and `mise.toml`. The pins only move once `template/hk.pkl.jinja` and `template/mise.toml.jinja` are bumped and a new `go-tools` release lands, at which point the copier `packageRule` picks it up like any other template change.

`go-tools`' own `.renovaterc.json` (this repo's config, distinct from the `go-renovaterc.json` preset it publishes) does not extend `presets/copier-owned-files`, so Renovate keeps `go-tools/hk.pkl` and `mise.toml` (hand-maintained repo tooling, not Copier outputs) current, and three extra `customManagers` cover the pins in `template/hk.pkl.jinja` and `template/mise.toml.jinja`, which nothing else keeps current. The template's `jdx/hk` managers, like the preset's, only offer versions that `hk-config` advertises as `hk-vX.Y.Z` releases, since other pairings fail to load. `jdx/hk` and `hugoh/hk-config` bumps land together in the monthly `dev tools` PR (`template dev tools` for the template's pins, so they cut one `go-tools` release), both with the 7-day soak: hk refuses to run when it is older than hk-config's `min_hk_version`, so an hk-config bump must not arrive without the hk it needs, and the shared soak keeps hk-config from maturing first.

To update by hand: run `copier update` inside the repo.

See `copier.yml` in this repo for the full list of variables (coverage thresholds, tool version pins, per-project golangci-lint deltas, etc).

### Releasing go-tools itself

`go-tools`'s own `ci.yml` has a `release` job (push-to-main only, after `hk` passes) that runs `cocogitto bump --auto` and pushes the resulting tag using the default `GITHUB_TOKEN`. Version bumps follow Conventional Commits as usual (`fix:` → patch, `feat:` → minor, breaking change → major); merge a conventional-commit PR to main and a new tag appears automatically. No manual `git tag` is needed.

### Files a repo embeds but does not commit (`has_prebuild`)

Some repos `go:embed` or read files that are fetched or generated rather than committed (a built stylesheet, a vendored script). Committing them means a bot or a person has to regenerate and commit on every dependency bump, and the stale-files check fails the bump's own PR. Set `has_prebuild: true` instead, with:

- `prebuild_depends`: repo mise tasks that produce the files (for example `["vendor-web"]`). Prefer this: a task that mise runs itself can declare `sources` and `outputs`, so mise skips it when they are up to date. A task that leaves an unchanged output alone should still `touch` it, or mise sees the sources as newer and reruns it every time.
- `prebuild_cmd`: shell commands to run after those tasks, for anything not worth a task. Commands are run by the script, not by mise, so they are never skipped.
- `prebuild_outputs`: globs of what they produce.

The template then adds a `prebuild` mise task and makes `build`, `test`, `lint-go`, `lint-deadcode` (and `dev`, `fuzz`, `test-int` where they exist) depend on it, so `mise ci` and every local task regenerate first. The outputs are also added to the `sources` of `build` and `test`: mise skips a task whose sources are unchanged, which would otherwise reuse a binary built from stale files. The command should leave a file untouched when its content is unchanged, so an unchanged input does not force a rebuild.

The repo has to take care of the rest:

- Gitignore the outputs.
- Make the package compile without them (for example `go:embed` a directory that also holds committed files), because `hk` runs `golangci-lint` directly and not through mise, and `go build` or `go install` outside mise will not run `prebuild`.
- Fail clearly at runtime, or mark the version, when a binary was built without them.

---

## Reusable workflows

Referenced automatically by the templated `.github/workflows/ci.yml` via `uses:`. Not meant to be used directly, but documented here for completeness:

- `go-hk.yml` — runs `hk check` (lint/format/security checks via mise+hk).

- `go-ci.yml` — runs `mise ci` (build, test, coverage).

- `go-release.yml` — cocogitto version bump + goreleaser release, triggered by a tag push.

- `go-tool-compat.yml` — runs a repo's integration tests against the newest few version series of a mise tool (version list via `hugoh/gh-workflows/mise-latest-versions`). **Opt-in**, not wired by the template — used by `hrd` and `jj-trim`, which exec a real `jj`. Add a caller workflow with its own triggers:

  ```yaml
  # .github/workflows/jj-compat.yml
  name: jj compatibility
  on:
    push: { branches: [main], paths: ["internal/jj/**", "go.mod", "go.sum", ".github/workflows/jj-compat.yml"] }
    pull_request: { branches: [main], paths: ["internal/jj/**", "go.mod", "go.sum", ".github/workflows/jj-compat.yml"] }
    schedule: [{ cron: "0 6 * * 1" }] # catch tool releases landed between PRs
    workflow_dispatch:
  permissions: {}
  jobs:
    jj:
      uses: hugoh/go-tools/.github/workflows/go-tool-compat.yml@<sha>
      permissions:
        contents: read
      with:
        tool: jj
        test-target: "./internal/jj/..."
  ```

  Inputs: `tool` (required, mise tool name), `test-target` (required, go package pattern), `level` (`major`/`minor`/`patch`, default `minor`), `count` (default `3`). The test step exports `REQUIRE_INTEGRATION=1` — consumer test helpers should turn "tool not on PATH" from a skip into a hard failure when it's set, so a broken tool release can't pass by being skipped.

### Manually forcing a version bump in a consumer repo

`cog bump --auto` (the default, run on every push to `main`) never crosses the `0.x → 1.x` boundary on its own — per SemVer, a breaking change in `0.x.y` bumps the _minor_, since anything can break pre-1.0 by definition. To force a specific bump through the normal, checked pipeline (`hk` → `goci` → `release`) instead of bypassing CI entirely, a repo built from this template (with `has_goreleaser: true`) can trigger its `ci.yml` manually with a `bump_type`:

```sh
gh workflow run ci.yml --ref main -f bump_type=major
```

(`bump_type` accepts `auto` (default), `patch`, `minor`, or `major`; also available via the Actions tab's "Run workflow" button.) The dispatch must target `main` — `go-release.yml` fails fast otherwise — and still runs `hk`/`goci` before releasing.

A pre-release does not need `main`: dispatch `ci.yml` on any branch with `version` set, for example `gh workflow run ci.yml --ref my-branch -f version=5.0.0-rc.1`. A version with a suffix is marked as a pre-release and published to the GitHub release only (goreleaser skips the Cloudsmith publishers and the Homebrew tap). Set `dry_run` to bump and validate without pushing the tag or publishing; it is allowed on any branch. A stable release can still only be dispatched on `main`.

### Re-running a failed release

Re-run the failed job: it finds the tag it already pushed and finishes that release, replacing files that were already uploaded. After a forced `bump_type`, a re-run stops instead of bumping a second time; dispatch `ci.yml` with `version` set to the tag it names.

---

## Renovate preset

Add to a repo's `.renovaterc.json` to inherit all shared Renovate config (this is what the Copier template generates):

```json
{
  "$schema": "https://docs.renovatebot.com/renovate-schema.json",
  "extends": [
    "github>hugoh/go-tools:go-renovaterc",
    "github>hugoh/go-tools//presets/binary",
    "github>hugoh/go-tools//presets/copier-owned-files"
  ]
}
```

`go-renovaterc.json` extends `renovate-config`'s shared `presets/base` (timezone, 7-day third-party and 1-day `hugoh/**` release-age soaks, monthly window, GitHub and OSV vulnerability alerts, automerge for linters, minor and digest updates, `hugoh/hk-config`'s custom managers), the same base `renovate-config`'s `default.json` builds on for non-Go repos.

The template picks `presets/binary` for repos that ship a binary (`has_goreleaser`) and the empty `presets/library` otherwise; `render-check` asserts the rendered `.renovaterc.json` extends the right one.

> **Note:** `go-renovaterc.json` in this repo root is the Renovate preset file. It is not package config.
