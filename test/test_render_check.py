"""Render the Copier template against fixtures and validate the output.

Invoked via `mise run render-check`, also by CI's `render-check` job.
"""

import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import copier
import pytest
import yaml
from plumbum import local

ROOT = Path(__file__).resolve().parent.parent

FIXTURES = sorted((ROOT / "test" / "fixtures").glob("*.yml"))
CASES = [(f.stem, f) for f in FIXTURES] + [("defaults", None)]

# copier.run_copy(vcs_ref="HEAD") warns whenever ROOT's git working tree has
# uncommitted changes, which is routinely true while iterating locally (and
# harmless: it's just describing how it already resolves "HEAD" against a
# dirty tree, not a problem with the render).
pytestmark = pytest.mark.filterwarnings("ignore::copier.errors.DirtyLocalWarning")


@contextmanager
def file_lock(path):
    """Serialize a block across pytest-xdist worker processes.

    hk's `validate` reads/writes a shared pkl package cache (~/.pkl/cache)
    that isn't safe under concurrent access (observed: intermittent,
    differing pkl parse errors across parallel tmpdirs, even with each
    tmpdir given its own HK_CACHE_DIR).
    """
    with open(path, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def shared_dir(tmp_path_factory):
    """A directory shared by this run's workers, but never by another run."""
    base = tmp_path_factory.getbasetemp()
    return base.parent if "PYTEST_XDIST_WORKER" in os.environ else base


def run(cmd, cwd=None, env=None):
    proc = subprocess.run(
        cmd, cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    return proc.returncode == 0, proc.stdout + proc.stderr


def report(failures):
    if failures:
        pytest.fail("\n\n".join(failures), pytrace=False)


@pytest.fixture(params=CASES, ids=[c[0] for c in CASES])
def rendered(request, tmp_path, tmp_path_factory):
    """(label, answers, project): the template rendered once per case and run.

    Tests must not write to `project`: other tests and workers share it.
    """
    label, data_file = request.param
    answers = yaml.safe_load(data_file.read_text()) if data_file is not None else {}
    project = shared_dir(tmp_path_factory) / f"rendered-{label}"
    with file_lock(project.with_suffix(".lock")):
        if not project.exists():
            fresh = tmp_path / "rendered"
            copier.run_copy(
                str(ROOT),
                str(fresh),
                data={**answers, "project_name": label},
                vcs_ref="HEAD",
                defaults=True,
                unsafe=True,
                quiet=True,
            )
            fresh.rename(project)
    return label, answers, project


def test_dev_task(rendered):
    _, answers, project = rendered
    failures = []
    expect_dev = answers.get("has_executable", True)
    dev_exists = (project / "mise-tasks" / "dev").exists()
    if dev_exists != expect_dev:
        failures.append(
            f"mise-tasks/dev existence ({dev_exists}) doesn't match "
            f"has_executable ({expect_dev})",
        )
    report(failures)


def test_prebuild_tasks(rendered):
    _, answers, project = rendered
    failures = []
    # has_prebuild adds a `prebuild` task and makes every task that compiles Go
    # depend on it, so what a repo embeds but does not commit exists first.
    expect_prebuild = answers.get("has_prebuild", False)
    prebuild_task = project / "mise-tasks" / "prebuild"
    if prebuild_task.exists() != expect_prebuild:
        failures.append(
            f"mise-tasks/prebuild existence ({prebuild_task.exists()}) doesn't "
            f"match has_prebuild ({expect_prebuild})"
        )
    if expect_prebuild and prebuild_task.exists():
        if not os.access(prebuild_task, os.X_OK):
            failures.append("mise-tasks/prebuild is not executable")
        for cmd in answers.get("prebuild_cmd", []):
            if cmd not in prebuild_task.read_text():
                failures.append(f"mise-tasks/prebuild lacks prebuild_cmd {cmd!r}")
        # Tasks it names run as tasks of their own, so mise can skip them when
        # their sources and outputs say they are up to date.
        prebuild_depends = json.loads(
            next(
                (
                    line.split("=", 1)[1]
                    for line in prebuild_task.read_text().splitlines()
                    if line.startswith("#MISE depends=")
                ),
                "[]",
            )
        )
        if prebuild_depends != answers.get("prebuild_depends", []):
            failures.append(
                f"mise-tasks/prebuild depends on {prebuild_depends}, expected "
                f"prebuild_depends {answers.get('prebuild_depends', [])}"
            )
    for name in (
        "build",
        "test",
        "lint-go",
        "lint-deadcode",
        "dev",
        "fuzz",
        "test-int",
    ):
        task = project / "mise-tasks" / name
        if not task.exists():
            continue
        directives = {
            line.split("=", 1)[0]: line.split("=", 1)[1]
            for line in task.read_text().splitlines()
            if line.startswith("#MISE ") and "=" in line
        }
        depends = json.loads(directives.get("#MISE depends", "[]"))
        if ("prebuild" in depends) != expect_prebuild:
            failures.append(
                f"mise-tasks/{name} depends on prebuild ({'prebuild' in depends}), "
                f"expected {expect_prebuild}"
            )
    report(failures)


def test_golangci_settings(rendered):
    _, answers, project = rendered
    failures = []
    golangci = yaml.safe_load((project / ".golangci.yml").read_text())
    expect_settings = yaml.safe_load(answers.get("golangci_settings", ""))
    if golangci["linters"].get("settings") != expect_settings:
        failures.append(
            f".golangci.yml linter settings are {golangci['linters'].get('settings')}, "
            f"expected {expect_settings}"
        )
    report(failures)


def test_mise_toml_is_valid(rendered):
    _, _, project = rendered
    failures = []
    try:
        tomllib.loads((project / "mise.toml").read_text())
    except tomllib.TOMLDecodeError as e:
        failures.append(f"generated mise.toml is not valid TOML:\n{e}")
    report(failures)


def test_workflow_pins(rendered):
    _, _, project = rendered
    failures = []
    ci_yml = (project / ".github" / "workflows" / "ci.yml").read_text()
    # Every go-tools reusable-workflow `uses:` must be a commit-hash pin
    # followed by a `# <version>` comment. Renovate's github-actions manager
    # is disabled for hugoh/go-tools in consumer repos, so this comment is
    # only ever refreshed by `copier update` regenerating the file — it must
    # come from the template, not be hand-added downstream.
    for line in ci_yml.splitlines():
        stripped = line.strip()
        if stripped.startswith("uses: hugoh/go-tools/") and not re.search(
            r"@[0-9a-f]{7,40} # \S", stripped
        ):
            failures.append(
                f"go-tools reusable workflow not hash+version pinned:\n{line}"
            )

    # pinact in the consumer's hk and go-tools' Renovate regex manager both
    # need the version comment on ci.yml's gh-workflows pins.
    for line in ci_yml.splitlines():
        if "uses: hugoh/gh-workflows/" in line and not re.search(
            r"@[0-9a-f]{40} # v\S+$", line
        ):
            failures.append(f"gh-workflows pin lacks a hash or version:\n{line}")
    report(failures)


def test_required_check_names(rendered):
    _, _, project = rendered
    failures = []
    # A required check is named `<caller job> / <callee job>`; one more
    # `uses:` hop adds a segment and renames the check, which silently
    # blocks every consumer PR whose branch protection requires the old name.
    # So a go-tools workflow a consumer calls must hold real jobs, not
    # forward to yet another reusable workflow.
    for workflow in sorted((project / ".github" / "workflows").glob("*.yml")):
        for job_id, job in yaml.safe_load(workflow.read_text()).get("jobs", {}).items():
            match = re.match(
                r"hugoh/go-tools/\.github/workflows/([^@]+)@", job.get("uses", "")
            )
            if not match:
                continue
            callee = yaml.safe_load(
                (ROOT / ".github" / "workflows" / match[1]).read_text()
            )
            nested = [k for k, j in callee["jobs"].items() if "uses" in j]
            if nested:
                failures.append(
                    f"{workflow.name} job '{job_id}' calls {match[1]}, whose jobs "
                    f"{nested} call other reusable workflows: the required check "
                    f"name would gain a segment"
                )
    report(failures)


def test_repo_checks_are_rendered(rendered):
    _, _, project = rendered
    failures = []
    # The Conventional-Commit PR-title check is unconditional: every repo
    # from this template cuts a GitHub release from its commit history (cog
    # bump, with or without goreleaser), so every one needs the gate.
    if not (project / ".github" / "workflows" / "semantic-pr.yml").is_file():
        failures.append(".github/workflows/semantic-pr.yml was not rendered")

    if "profile: default" not in (project / ".github" / "arbitre.yaml").read_text():
        failures.append(".github/arbitre.yaml does not set profile: default")
    report(failures)


def test_release_job(rendered):
    _, answers, project = rendered
    failures = []
    ci_yml = (project / ".github" / "workflows" / "ci.yml").read_text()
    # Every project - library or binary - gets an automatic semver tag and
    # GitHub release from its conventional-commit history. Only binary
    # projects (has_goreleaser: true) additionally build/publish artifacts.
    # This regression-tests the bug where the whole release job, tagging
    # included, was gated behind has_goreleaser: libraries went unreleased
    # silently (no test failure) because nothing asserted the job existed.
    expect_goreleaser = answers.get("has_goreleaser", False)
    ci_jobs = yaml.safe_load(ci_yml).get("jobs", {})
    release_job = ci_jobs.get("release")
    if release_job is None:
        failures.append("ci.yml has no 'release' job - releases would never be cut")
    else:
        got_has_goreleaser = release_job.get("with", {}).get("has_goreleaser")
        if got_has_goreleaser != expect_goreleaser:
            failures.append(
                f"release job's has_goreleaser input is {got_has_goreleaser!r}, "
                f"expected {expect_goreleaser!r}"
            )
    report(failures)


def test_ci_gate(rendered):
    _, answers, project = rendered
    failures = []
    ci_yml = (project / ".github" / "workflows" / "ci.yml").read_text()
    ci_jobs = yaml.safe_load(ci_yml)["jobs"]

    # `ci-gate` is the one required check: it aggregates every job that must
    # pass, and everything that publishes waits on it alone, so a new CI job is
    # added to its `needs` instead of to each downstream job.
    def needs_of(job):
        needs = job.get("needs", [])
        return [needs] if isinstance(needs, str) else list(needs)

    # The site is built before ci-gate, on PRs too, so a broken site blocks the
    # merge; only the deploy waits for the gate, and only a push to main deploys.
    expect_pages = answers.get("has_pages", False)
    for name in ("site", "pages"):
        if (name in ci_jobs) != expect_pages:
            failures.append(
                f"ci.yml '{name}' job existence ({name in ci_jobs}) doesn't "
                f"match has_pages ({expect_pages})"
            )
    if expect_pages and {"site", "pages"} <= ci_jobs.keys():
        site, pages = ci_jobs["site"], ci_jobs["pages"]
        for name, job, workflow, permissions in (
            ("site", site, "pages-build", {"contents": "read"}),
            ("pages", pages, "pages-deploy", {"pages": "write", "id-token": "write"}),
        ):
            if not re.fullmatch(
                rf"hugoh/gh-workflows/\.github/workflows/{workflow}\.yml@[0-9a-f]{{40}}",
                job["uses"],
            ):
                failures.append(
                    f"{name} uses {job['uses']}, expected a commit-hash pin of "
                    f"gh-workflows' {workflow}.yml"
                )
            if job.get("permissions") != permissions:
                failures.append(
                    f"{name} permissions are {job.get('permissions')}, "
                    f"expected {permissions}"
                )
        if "if" in site or "needs" in site:
            failures.append("site must run unconditionally: ci-gate waits on it")
        if site.get("with") != {"path": answers["pages_dir"]}:
            failures.append(
                f"site inputs are {site.get('with')}, expected path "
                f"{answers['pages_dir']!r}"
            )
        if (
            pages.get("if")
            != "github.event_name == 'push' && github.ref == 'refs/heads/main'"
        ):
            failures.append(f"pages must deploy only on push to main: {pages}")

    gate = ci_jobs.get("ci-gate")
    if gate is None:
        failures.append("ci.yml has no 'ci-gate' job - no single required check")
    else:
        expect_needs = ["hk", "goci"] + (["site"] if expect_pages else [])
        if needs_of(gate) != expect_needs:
            failures.append(
                f"ci-gate needs {needs_of(gate)}, expected exactly {expect_needs}"
            )
        if gate.get("if") != "always()":
            failures.append(
                "ci-gate must run `if: always()`: a skipped gate reads as passing"
            )
        if not re.search(r"re-actors/alls-green@[0-9a-f]{40} # v\S+", ci_yml):
            failures.append("ci-gate's alls-green is not hash+version pinned")
        for name in ("pages", "release"):
            if name in ci_jobs and needs_of(ci_jobs[name]) != ["ci-gate"]:
                failures.append(
                    f"{name} needs {needs_of(ci_jobs[name])}, expected ['ci-gate']"
                )
    report(failures)


def test_renovate_preset(rendered):
    _, answers, project = rendered
    failures = []
    expect_goreleaser = answers.get("has_goreleaser", False)
    # The Renovate preset must follow has_goreleaser (binary repos tag Go
    # bumps `fix`, libraries stay `chore`) and must name a preset that exists.
    renovaterc = (project / ".renovaterc.json").read_text()
    renovaterc = re.sub(r"^\s*//.*$", "", renovaterc, flags=re.MULTILINE)
    expect_preset = "binary" if expect_goreleaser else "library"
    preset_ref = f"github>hugoh/go-tools//presets/{expect_preset}"
    if preset_ref not in json.loads(renovaterc)["extends"]:
        failures.append(f".renovaterc.json doesn't extend {preset_ref}")
    if not (ROOT / "presets" / f"{expect_preset}.json").is_file():
        failures.append(f"presets/{expect_preset}.json does not exist")
    report(failures)


def test_goreleaser_config(rendered):
    _, answers, project = rendered
    failures = []
    ci_yml = (project / ".github" / "workflows" / "ci.yml").read_text()
    ci_jobs = yaml.safe_load(ci_yml)["jobs"]
    expect_goreleaser = answers.get("has_goreleaser", False)
    goreleaser_yml_exists = (project / ".goreleaser.yml").exists()
    if goreleaser_yml_exists != expect_goreleaser:
        failures.append(
            f".goreleaser.yml existence ({goreleaser_yml_exists}) doesn't match "
            f"has_goreleaser ({expect_goreleaser})",
        )

    # package_format: binary is for gh extensions, which publish raw
    # per-platform binaries instead of deb/rpm packages - regression-tests
    # that the two block types never both appear (or both go missing).
    if goreleaser_yml_exists:
        goreleaser_yml = yaml.safe_load((project / ".goreleaser.yml").read_text())
        expect_binary = answers.get("package_format", "nfpm") == "binary"
        has_archives = goreleaser_yml.get("archives") is not None
        has_nfpms = goreleaser_yml.get("nfpms") is not None
        if has_archives != expect_binary or has_nfpms == expect_binary:
            failures.append(
                f".goreleaser.yml archives/nfpms blocks don't match "
                f"package_format=binary ({expect_binary}): "
                f"archives={has_archives}, nfpms={has_nfpms}"
            )

    if goreleaser_yml_exists:
        expect_apt = answers.get("package_format", "nfpm") == "nfpm"
        got_apt = goreleaser_yml.get("publishers") is not None
        if got_apt != expect_apt:
            failures.append(
                f".goreleaser.yml publishers block ({got_apt}) doesn't match "
                f"package_format ({expect_apt})"
            )
        if expect_apt:
            cmd = " ".join(goreleaser_yml["publishers"][0]["cmd"].split())
            if "*_armv7.deb)" not in cmd:
                failures.append(
                    "cloudsmith publisher must skip armv7 debs: they share "
                    "armhf with armv6 and Cloudsmith rejects the duplicate"
                )
            repo = f"hugoh-oss/{answers['project_name']}/"
            for fmt in ("deb", "rpm"):
                if not any(
                    f"cloudsmith push {fmt} -W {repo}" in " ".join(p["cmd"].split())
                    for p in goreleaser_yml["publishers"]
                ):
                    failures.append(
                        f"no cloudsmith publisher pushes .{fmt} to {repo} with -W "
                        "(waiting for sync can outlast the release job timeout)"
                    )
            if not all("--republish" in p["cmd"] for p in goreleaser_yml["publishers"]):
                failures.append("a release re-run must be able to push packages again")
        if not goreleaser_yml["release"].get("replace_existing_artifacts"):
            failures.append("a release re-run must be able to replace its artifacts")
        release_yml = (ROOT / ".github/workflows/go-release.yml").read_text()
        lookups = re.findall(r"^ *(repos=\$\(.*\))$", release_yml, re.MULTILINE)
        if len(lookups) != 2:
            failures.append(f"go-release.yml looks up {len(lookups)} times, expected 2")
        expect_repos = f"hugoh-oss/{answers['project_name']}" if expect_apt else ""
        for lookup in lookups:
            found = subprocess.run(
                ["bash", "-eo", "pipefail", "-c", f'{lookup}\necho "$repos"'],
                check=False,
                cwd=project,
                capture_output=True,
                text=True,
            )
            if (found.returncode, found.stdout.strip()) != (0, expect_repos):
                failures.append(
                    f"go-release.yml finds Cloudsmith repos {found.stdout.strip()!r} "
                    f"(exit {found.returncode}), expected {expect_repos!r}"
                )
        release_secrets = ci_jobs["release"].get("secrets", {})
        if expect_apt and "cloudsmith_api_key" not in release_secrets:
            failures.append("release job does not pass cloudsmith_api_key")

    if goreleaser_yml_exists:
        for archive in goreleaser_yml.get("archives") or []:
            if "format" in archive:
                failures.append(
                    ".goreleaser.yml archives use deprecated 'format'; use 'formats'"
                )
    report(failures)


def test_install_md(rendered):
    _, answers, project = rendered
    failures = []
    goreleaser_yml_exists = (project / ".goreleaser.yml").exists()
    expect_apt = answers.get("package_format", "nfpm") == "nfpm"
    install_md = project / "INSTALL.md"
    if install_md.exists() != goreleaser_yml_exists:
        failures.append("INSTALL.md must exist exactly when has_goreleaser is set")
    if install_md.exists():
        text = install_md.read_text()
        for needle, expected in [
            ("setup.deb.sh", expect_apt),
            ("setup.rpm.sh", expect_apt),
            (
                f"brew install hugoh/tap/{answers['project_name']}",
                answers.get("has_homebrew_cask", False),
            ),
        ]:
            if (needle in text) != expected:
                failures.append(f"INSTALL.md {needle!r} presence should be {expected}")
    report(failures)


def test_hk_pins_match(rendered):
    _, _, project = rendered
    failures = []
    # hk itself only rejects an hk older than hk-config needs, so a mise.toml
    # pin that has drifted ahead of hk.pkl's would otherwise render cleanly.
    mise_hk = tomllib.loads((project / "mise.toml").read_text())["tools"]["hk"]
    pkl_hk = set(
        re.findall(
            r"jdx/hk/releases/download/v[^/]+/hk@([^#]+)#",
            (project / "hk.pkl").read_text(),
        )
    )
    if pkl_hk != {mise_hk}:
        failures.append(f"hk.pkl pins hk {sorted(pkl_hk)}, mise.toml pins {mise_hk}")
    report(failures)


def test_managed_marker(rendered):
    _, _, project = rendered
    failures = []
    marker = "managed by hugoh/go-tools via copier"
    for path in sorted(project.rglob("*")):
        if not path.is_file() or ".git" in path.parts:
            continue
        if path.name == ".copier-answers.yml":
            continue
        if marker not in path.read_text():
            failures.append(
                f'{path.relative_to(project)} is missing the "{marker}" marker'
            )
    report(failures)


def test_tools(rendered, tmp_path, tmp_path_factory):
    label, _, shared_project = rendered
    project = tmp_path / "project"
    shutil.copytree(shared_project, project)
    failures = []
    cache_dir = shared_dir(tmp_path_factory)
    hk_lock_path = cache_dir / "hk-validate.lock"

    def cached_check(check_name, inputs, fn):
        """Run fn() once per unique content of `inputs`, sharing the result
        with any other case (in any xdist worker) whose inputs hash the same.

        Only worth it for checks scoped to specific files/globs, where
        several cases plausibly render byte-identical content (e.g. most
        mise-tasks/* scripts and mise.toml's [tools] table aren't
        project_name-parameterized). Checks that scan the whole rendered
        tree ('.') aren't wrapped in this - they almost always differ by
        project_name/description alone, so hashing the full tree would just
        add cost without ever hitting the cache.
        """
        hasher = hashlib.sha256()
        for p in sorted(Path(p) for p in inputs):
            hasher.update(str(p.relative_to(project)).encode())
            hasher.update(p.read_bytes())
        key = f"{check_name}-{hasher.hexdigest()[:16]}"
        result_path = cache_dir / f"{key}.json"
        lock_path = cache_dir / f"{key}.lock"
        with file_lock(lock_path):
            if result_path.exists():
                cached = json.loads(result_path.read_text())
                return cached["ok"], cached["log"]
            ok, log = fn()
            result_path.write_text(json.dumps({"ok": ok, "log": log}))
            return ok, log

    mise_tasks_files = glob.glob(str(project / "mise-tasks" / "*"))
    workflow_files = glob.glob(str(project / ".github" / "workflows" / "*.yml"))

    def hk_validate():
        def run_locked():
            # hk's `validate` reads/writes a shared pkl package cache
            # (~/.pkl/cache) that isn't safe under concurrent access
            # (observed: intermittent, differing pkl parse errors across
            # parallel tmpdirs, even with each tmpdir given its own
            # HK_CACHE_DIR) - serialize against other xdist worker
            # processes via file_lock. It can still run concurrently with
            # this case's other, unrelated checks.
            with file_lock(hk_lock_path):
                # The rendered project's hk, not this repo's: they differ
                # while only one of the two pins has been bumped.
                hk_pin = tomllib.loads((project / "mise.toml").read_text())["tools"][
                    "hk"
                ]
                return run(
                    ["mise", "exec", f"hk@{hk_pin}", "--", "hk", "validate"],
                    cwd=project,
                    env={
                        **os.environ,
                        "MISE_TRUSTED_CONFIG_PATHS": str(project),
                        "MISE_EXEC_AUTO_INSTALL": "false",
                    },
                )

        return cached_check("hk-validate", [project / "hk.pkl"], run_locked)

    def mise_install():
        def do_install():
            return run(
                ["mise", "install"],
                cwd=project,
                env={
                    **os.environ,
                    "MISE_TRUSTED_CONFIG_PATHS": str(project),
                    "MISE_YES": "1",
                    # Fresh CI runners (no user mise config) default the npm
                    # backend to aube, which enforces stricter checks than
                    # npm/bun - notably rejecting packages that drop
                    # provenance attestation after a prior version had it.
                    # Force it here so render-check matches what consumer
                    # repos' CI actually hits, rather than whatever backend
                    # happens to be configured on the machine running this
                    # test.
                    "MISE_NPM_PACKAGE_MANAGER": "aube",
                },
            )

        # Only has_goreleaser varies the rendered [tools] table across
        # cases - every other tool pin is unconditional - so most cases
        # share byte-identical mise.toml content. go.toml lives outside
        # mise.toml but still feeds `mise install`, so it's part of the key.
        return cached_check(
            "mise-install",
            [
                project / "mise.toml",
                project / ".config" / "mise" / "conf.d" / "go.toml",
            ],
            do_install,
        )

    checks = {
        "shellcheck": lambda: cached_check(
            "shellcheck",
            mise_tasks_files,
            lambda: run(["shellcheck", *mise_tasks_files]),
        ),
        "shellharden": lambda: cached_check(
            "shellharden",
            mise_tasks_files,
            lambda: run(["shellharden", "--check", *mise_tasks_files]),
        ),
        "arbitre": lambda: cached_check(
            "arbitre",
            workflow_files,
            lambda: run(["arbitre", *workflow_files]),
        ),
        "rumdl check": lambda: run(
            ["rumdl", "check", "--no-cache", "--exclude", "README.md", "."],
            cwd=project,
        ),
        "tombi format check": lambda: run(
            ["tombi", "format", "--check", "."],
            cwd=project,
        ),
        # ryl is deliberately not checked here: it requires a rules config
        # (.yamllint/ryl.toml) to do anything, and that file is
        # hand-maintained per consumer repo, not part of this Copier
        # template's own output.
        "biome check": lambda: run(
            ["biome", "check", "--no-errors-on-unmatched", "."],
            cwd=project,
        ),
        "golangci-lint config check": lambda: cached_check(
            "golangci-lint-config",
            [project / ".golangci.yml"],
            lambda: run(
                ["golangci-lint", "linters", "-c", ".golangci.yml"], cwd=project
            ),
        ),
        "mise install": mise_install,
        "hk validate": hk_validate,
    }

    if (project / ".goreleaser.yml").exists():
        run(["git", "init", "-q"], cwd=project)
        run(
            ["git", "remote", "add", "origin", f"https://github.com/hugoh/{label}.git"],
            cwd=project,
        )
        checks["goreleaser check"] = lambda: run(
            ["mise-tasks/lint-release"],
            cwd=project,
            env={**os.environ, "TAP_GITHUB_TOKEN": "x", "CLOUDSMITH_API_KEY": "x"},
        )

    # These checks are independent of each other (aside from hk_validate's
    # own cross-process locking above), so run them concurrently rather than
    # one at a time - subprocess.run releases the GIL while blocked, so
    # threads are enough here without an asyncio rewrite. Sized as this
    # worker's fair share of the machine's CPUs: pytest-xdist is running
    # PYTEST_XDIST_WORKER_COUNT copies of this same pool concurrently for
    # other cases, so dividing avoids the combined thread count oversubscribing
    # the machine. Never exceeds len(checks), since more threads than tasks
    # buys nothing.
    xdist_workers = int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", "1"))
    max_workers = max(1, min(len(checks), (os.cpu_count() or 4) // xdist_workers))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        results = dict(zip(checks, pool.map(lambda fn: fn(), checks.values())))

    for name, (ok, log) in results.items():
        if not ok:
            failures.append(f"{name} failed:\n{log}")
    report(failures)


def test_mise_toml_jinja_is_raw_toml():
    """template/mise.toml.jinja must parse as TOML in its raw, unrendered form.

    Renovate's `mise` manager reads this file as literal TOML *before* any
    Jinja rendering happens, to keep tool pins (hk, etc.) current. A Jinja
    block tag written on its own line (e.g. an `[%- if %]`) is indistinguishable
    from a TOML table header to that parser, which silently drops every pin in
    the file from Renovate's view — not just the one inside the conditional.
    This regression is invisible to the render-check above, since it only
    ever inspects the *rendered* output, never the raw template source.
    """
    raw = (ROOT / "template" / "mise.toml.jinja").read_text()
    try:
        tomllib.loads(raw)
    except tomllib.TOMLDecodeError as e:
        pytest.fail(
            "template/mise.toml.jinja isn't valid TOML in its raw, "
            "unrendered form, which means Renovate's `mise` manager can't "
            "parse it and silently stops tracking every tool pin in this "
            "file. Any Jinja control-flow tag (`[%- if %]`, `[%- endif %]`, "
            "etc.) must be kept behind a leading `#` so the raw source still "
            "reads as a TOML comment line to a plain TOML parser.\n\n"
            f"{e}",
            pytrace=False,
        )


GO_TOML = Path(".config") / "mise" / "conf.d" / "go.toml"


def go_version(project_dir):
    return tomllib.loads((project_dir / GO_TOML).read_text())["tools"]["go"]


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def commit_all(cwd, message):
    git(cwd, "add", "-A")
    git(cwd, "commit", "-q", "-m", message)


HERMETIC_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


@pytest.fixture
def hermetic_git(monkeypatch):
    """Keep the developer's global git config (identity, core.hooksPath's hk
    pre-commit hook, ...) out of the throwaway repos, including the temp
    commits `copier update` makes itself. plumbum snapshots os.environ at
    import, so copier's git calls only see it through `local.env`."""
    for key, value in HERMETIC_GIT_ENV.items():
        monkeypatch.setenv(key, value)
    with local.env(**HERMETIC_GIT_ENV):
        yield


@pytest.mark.parametrize("template_reseeds_go", [False, True])
@pytest.mark.usefixtures("hermetic_git")
def test_copier_update_keeps_renovate_go_bump(template_reseeds_go, tmp_path):
    """A Go bump committed in a consumer must survive `copier update`.

    .config/mise/conf.d/go.toml is Renovate-owned in consumer repos and only
    seeded by the template (`_skip_if_exists`). Copier's update is diff-based,
    so this also covers the template later bumping its own seed value.
    """
    template = tmp_path / "template-repo"
    template.mkdir()
    shutil.copy(ROOT / "copier.yml", template / "copier.yml")
    shutil.copytree(ROOT / "template", template / "template")
    copier_yml = template / "copier.yml"
    # copier.yml pins _src_path to the GitHub URL; `copier update` would
    # otherwise clone that instead of this local template repo.
    copier_yml.write_text(
        re.sub(r"(?m)^_src_path: .*$", f"_src_path: {template}", copier_yml.read_text())
    )
    git(template, "init", "-q")
    commit_all(template, "v1")
    git(template, "tag", "v1.0.0")

    project = tmp_path / "project"
    copier.run_copy(
        str(template),
        str(project),
        data={"project_name": "sticky"},
        vcs_ref="v1.0.0",
        defaults=True,
        unsafe=True,
        quiet=True,
    )
    git(project, "init", "-q")
    commit_all(project, "copier copy")

    seeded = go_version(project)
    renovate_bump = "1.99.0"
    assert seeded != renovate_bump
    go_toml = project / GO_TOML
    go_toml.write_text(go_toml.read_text().replace(seeded, renovate_bump))
    commit_all(project, "renovate: bump go")

    mise_toml = template / "template" / "mise.toml.jinja"
    mise_toml.write_text(
        mise_toml.read_text().replace('golangci-lint = "', 'golangci-lint = "9.', 1)
    )
    if template_reseeds_go:
        template_go_toml = template / "template" / GO_TOML
        template_go_toml.write_text(
            template_go_toml.read_text().replace(seeded, "1.28.0")
        )
    commit_all(template, "v2")
    git(template, "tag", "v2.0.0")

    copier.run_update(
        str(project),
        vcs_ref="v2.0.0",
        defaults=True,
        overwrite=True,
        unsafe=True,
        quiet=True,
    )

    assert 'golangci-lint = "9.' in (project / "mise.toml").read_text(), (
        "update didn't apply the new template version at all"
    )
    assert "<<<<<<<" not in go_toml.read_text(), "update conflicted on go.toml"
    assert not list(project.rglob("*.rej"))
    assert go_version(project) == renovate_bump


@pytest.mark.parametrize(
    "tag,published", [("v1.2.3", ["deb", "rpm"]), ("v1.2.3-rc.1", [])]
)
@pytest.mark.usefixtures("hermetic_git")
def test_goreleaser_publishes_packages(tag, published, tmp_path, monkeypatch):
    """Run a real release, with a stand-in for the Cloudsmith CLI.

    `goreleaser check` doesn't evaluate templates, so a wrong field name in a
    publisher otherwise only shows once the GitHub release is already out.
    """
    project = tmp_path / "project"
    copier.run_copy(
        str(ROOT),
        str(project),
        data={"project_name": "demo", "has_goreleaser": True},
        vcs_ref="HEAD",
        defaults=True,
        unsafe=True,
        quiet=True,
    )

    # Keep what is published to GitHub out of it, and build a single platform.
    config_path = project / ".goreleaser.yml"
    config = yaml.safe_load(config_path.read_text())
    config["release"] = {"disable": True}
    config.pop("brews", None)
    config["builds"][0].update(goos=["linux"], goarch=["amd64"])
    config_path.write_text(yaml.safe_dump(config))

    (project / "go.mod").write_text("module example.com/demo\n\ngo 1.21\n")
    (project / "main.go").write_text("package main\n\nfunc main() {}\n")
    git(project, "init", "-q")
    git(project, "remote", "add", "origin", "https://github.com/hugoh/demo.git")
    commit_all(project, "feat: demo")
    git(project, "tag", tag)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "cloudsmith.log"
    cloudsmith = bin_dir / "cloudsmith"
    cloudsmith.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n')
    cloudsmith.chmod(0o755)

    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    monkeypatch.setenv("CLOUDSMITH_API_KEY", "x")
    ok, output = run(["goreleaser", "release", "--clean"], cwd=project)
    assert ok, output

    pushes = log.read_text().splitlines() if log.exists() else []
    assert sorted(push.split()[1] for push in pushes) == published, output


def release_step(name):
    workflow = yaml.safe_load((ROOT / ".github/workflows/go-release.yml").read_text())
    [step] = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == name
    ]
    return step


@pytest.mark.parametrize(
    "tags,inputs,attempt,released",
    [
        pytest.param([], {}, 1, "v0.1.1", id="auto"),
        pytest.param(["v0.1.1"], {}, 1, "", id="auto-already-released"),
        pytest.param(["v0.1.1"], {}, 2, "v0.1.1", id="auto-rerun"),
        pytest.param(["v0.2.0-rc.1"], {}, 1, "v0.2.0", id="auto-after-rc"),
        pytest.param(
            ["v0.1.1"], {"BUMP_TYPE": "major"}, 1, "v1.0.0", id="forced-on-released"
        ),
        pytest.param(
            ["v1.0.0"], {"BUMP_TYPE": "major"}, 2, None, id="forced-rerun-refused"
        ),
        pytest.param(
            ["v1.0.0-rc.1"],
            {"RELEASE_VERSION": "1.0.0-rc.2"},
            1,
            "v1.0.0-rc.2",
            id="second-rc",
        ),
        pytest.param(
            ["v1.0.0-rc.1", "v1.0.0-rc.2"],
            {"RELEASE_VERSION": "1.0.0"},
            1,
            "v1.0.0",
            id="final-after-rc",
        ),
        pytest.param(
            ["v1.0.0"], {"RELEASE_VERSION": "1.0.0"}, 2, "v1.0.0", id="version-rerun"
        ),
    ],
)
@pytest.mark.usefixtures("hermetic_git")
def test_release_tag(tags, inputs, attempt, released, tmp_path):
    """The job must release one tag, even with several on the same commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copy(ROOT / "template" / "cog.toml", repo / "cog.toml")
    git(repo, "init", "-q")
    commit_all(repo, "feat: a")
    git(repo, "tag", "v0.1.0")
    git(repo, "commit", "-q", "--allow-empty", "-m", "fix: b")
    for tag in tags:
        git(repo, "tag", tag)

    output = tmp_path / "output"
    output.touch()
    ok, log = run(
        ["bash", "-e", "-c", release_step("Semver release")["run"]],
        cwd=repo,
        env={
            **os.environ,
            "BUMP_TYPE": "auto",
            "RELEASE_VERSION": "",
            "GITHUB_RUN_ATTEMPT": str(attempt),
            "GITHUB_OUTPUT": str(output),
            **inputs,
        },
    )
    assert ok == (released is not None), log
    if released is not None:
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert outputs.get("tag") == released, log


def test_goreleaser_releases_the_pushed_tag():
    """Left alone, goreleaser prefers v1.0.0-rc.1 over v1.0.0 on one commit."""
    assert (
        'GORELEASER_CURRENT_TAG="$TAG" goreleaser release'
        in release_step("Push tag and Release")["run"]
    )


def test_prune_keeps_two_releases_while_the_newest_still_syncs():
    """Cloudsmith only settles an rpm's version once it has processed the file."""
    step = release_step("Prune old Cloudsmith packages")
    [program] = re.findall(r"--argjson keep \S+ '(.*?)'", step["run"], re.DOTALL)
    packages = [
        {
            "slug_perm": f"{release}-{arch}",
            "format": "rpm",
            "version": version,
            "filename": f"some-tool_{release}_linux_{arch}.rpm",
            "uploaded_at": f"2026-12-{day}T15:37:17.085978Z",
        }
        for release, arch, version, day in [
            ("0.5.5", "386", "0.5.5-1", 23),
            ("0.5.5", "amd64", "0.5.5", 23),
            ("0.5.5", "arm64", None, 23),
            ("0.4.8", "386", "0.4.8-1", 14),
            ("0.4.8", "amd64", "0.4.8-1", 14),
            ("0.4.7", "386", "0.4.7-1", 13),
        ]
    ]
    pruned = subprocess.run(
        ["jq", "-r", "--argjson", "keep", "2", program],
        input=json.dumps({"data": packages}),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert pruned == ["0.4.7-386"]


def test_cleanup_runs_last():
    """A failed prune must not leave Homebrew on the previous version."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/go-release.yml").read_text())
    names = [step.get("name") for step in workflow["jobs"]["release"]["steps"]]
    assert names[-1] == "Prune old Cloudsmith packages"


def test_tasks_always_run():
    """mise skips a task whose `sources` are unchanged, and those lists miss
    inputs (testdata, lint config) and removed outputs (cover.out, dist/)."""
    names = {
        "build",
        "fuzz",
        "gen",
        "lint-deadcode",
        "lint-go",
        "lint-mod",
        "test",
        "test-int",
    }
    seen = set()
    for task in (ROOT / "template" / "mise-tasks").iterdir():
        name = re.sub(r"\[%.*?%\]|\.jinja$", "", task.name)
        if name in names:
            seen.add(name)
            assert "#MISE sources=" not in task.read_text(), name
    assert seen == names


@pytest.mark.usefixtures("hermetic_git")
def test_changelog_groups(tmp_path):
    source = (
        ROOT / "template" / "[% if has_goreleaser %].goreleaser.yml[% endif %].jinja"
    )
    changelog = source.read_text().split("[%- raw %]")[1].split("[%- endraw %]")[0]
    config = yaml.safe_load(changelog)
    config.update(version=2, release={"disable": True})
    config["builds"] = [{"goos": ["linux"], "goarch": ["amd64"]}]
    (tmp_path / ".goreleaser.yml").write_text(yaml.safe_dump(config))
    (tmp_path / "go.mod").write_text("module example.com/demo\n\ngo 1.21\n")
    (tmp_path / "main.go").write_text("package main\n\nfunc main() {}\n")
    git(tmp_path, "init", "-q")
    git(tmp_path, "remote", "add", "origin", "https://github.com/hugoh/demo.git")
    commit_all(tmp_path, "feat: start")
    git(tmp_path, "tag", "v0.1.0")
    expected = {
        "feat(my-scope)!: a": "⚠️ Breaking Changes",
        "feat(my-scope): b": "Features",
        "fix(cli-x): c": "Bug Fixes",
        "docs(read-me): d": "Documentation",
        "fix(deps): e": "Dependency Updates",
        "refactor: f": "Others",
    }
    for message in expected:
        git(tmp_path, "commit", "-q", "--allow-empty", "-m", message)
    git(tmp_path, "tag", "v0.2.0")

    ok, log = run(["goreleaser", "release", "--clean", "--skip=publish"], cwd=tmp_path)
    assert ok, log
    grouped, heading = {}, None
    for line in (tmp_path / "dist" / "CHANGELOG.md").read_text().splitlines():
        if line.startswith("### "):
            heading = line.removeprefix("### ")
        elif line.startswith("* "):
            grouped[line.split(" ", 2)[2]] = heading
    assert grouped == expected


def test_shared_dir_is_per_run(tmp_path_factory, monkeypatch):
    """Else a `mise install` failure is cached for every later `-n 0` run."""
    base = tmp_path_factory.getbasetemp()
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    assert shared_dir(tmp_path_factory) == base.parent
    monkeypatch.delenv("PYTEST_XDIST_WORKER")
    assert shared_dir(tmp_path_factory) == base


def test_template_mise_tasks_are_executable():
    """mise silently ignores non-executable task files ("task not found")."""
    tasks = [p for p in (ROOT / "template" / "mise-tasks").iterdir() if p.is_file()]
    assert tasks
    not_executable = [p.name for p in tasks if not os.access(p, os.X_OK)]
    assert not not_executable


@pytest.mark.parametrize(
    "history,ok",
    [
        pytest.param(["feat: a", "fix: b"], True, id="no-tags"),
        pytest.param(["feat: a", "bad message"], False, id="no-tags-bad"),
        pytest.param(
            ["bad message", "TAG v0.1.0", "fix: b"], True, id="bad-before-tag"
        ),
        pytest.param(
            ["feat: a", "TAG v0.1.0", "bad message"], False, id="bad-after-tag"
        ),
        pytest.param(["feat: a", "TAG other-1", "fix: b"], True, id="unprefixed-tag"),
        pytest.param(
            ["bad message", "TAG other-1", "fix: b"], False, id="unprefixed-bad"
        ),
    ],
)
@pytest.mark.usefixtures("hermetic_git")
def test_lint_commits(history, ok, tmp_path):
    """lint-commits must work in a brand-new repo with no release tag yet.

    `cog check --from-latest-tag` errors with "unable to get any tag" until
    the first `v*` tag exists, which failed hk on every new repo's first PR.
    Neither file is Jinja-rendered, so they're used straight from template/.
    """
    shutil.copy(ROOT / "template" / "cog.toml", tmp_path / "cog.toml")
    git(tmp_path, "init", "-q")
    commit_all(tmp_path, "chore: init")
    for entry in history:
        if entry.startswith("TAG "):
            git(tmp_path, "tag", entry.removeprefix("TAG "))
        else:
            git(tmp_path, "commit", "-q", "--allow-empty", "-m", entry)

    passed, log = run(
        [str(ROOT / "template" / "mise-tasks" / "lint-commits")], cwd=tmp_path
    )
    assert passed == ok, log
