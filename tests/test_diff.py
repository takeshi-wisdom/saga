"""Tests for git-sourced diff computation, run against real temp repos."""

import json
import subprocess
from pathlib import Path

import pytest

import saga.diff as diff_mod
from saga.diff import (
    DiffResult,
    _is_test_path,
    compute_diff,
    current_branch,
    default_base,
    exclude_tests,
    pr_diff,
    repo_root_from,
    rev_parse,
)
from saga.model import SagaError, parse_hunks


def test_compute_diff_captures_changes_commits_and_stat(git_repo: Path):
    result = compute_diff(git_repo, "main", "feature")

    # The edit and the new file both appear in the diff text.
    assert "diff --git a/foo.py b/foo.py" in result.diff_text
    assert "+B" in result.diff_text
    assert "diff --git a/new.txt b/new.txt" in result.diff_text
    assert "+hello" in result.diff_text

    # One commit separates feature from main.
    assert len(result.commits) == 1
    assert "edit foo and add new.txt" in result.commits[0]

    # The diffstat mentions both files.
    assert "foo.py" in result.diffstat
    assert "new.txt" in result.diffstat


def test_compute_diff_empty_when_no_changes(empty_diff_repo: Path):
    result = compute_diff(empty_diff_repo, "main", "feature")
    assert result.diff_text == ""
    assert result.commits == []


def test_compute_diff_uses_symmetric_difference(git_repo: Path, git_env, tmp_path):
    """base...ref must not include commits made on base after the branch point.

    A commit added to ``main`` after ``feature`` diverged should not leak into
    the feature diff (that's the ``...`` symmetric-difference guarantee).
    """
    import subprocess

    def git(*args):
        subprocess.run(["git", *args], cwd=git_repo, check=True, env=git_env)

    git("checkout", "-q", "main")
    (git_repo / "on_main_only.txt").write_text("later\n")
    git("add", "-A")
    git("commit", "-q", "-m", "main-only")

    result = compute_diff(git_repo, "main", "feature")
    assert "on_main_only.txt" not in result.diff_text


def test_compute_diff_raises_on_bad_ref(git_repo: Path):
    import pytest

    with pytest.raises(RuntimeError, match="git diff failed"):
        compute_diff(git_repo, "main", "does-not-exist")


def test_rev_parse_resolves_and_reports_missing(git_repo: Path):
    sha = rev_parse(git_repo, "feature")
    assert len(sha) == 40
    assert rev_parse(git_repo, "no-such-ref") == ""


def test_current_branch(git_repo: Path):
    assert current_branch(git_repo) == "feature"


def test_current_branch_detached_head(git_repo: Path, git_env):
    import subprocess

    sha = rev_parse(git_repo, "feature")
    subprocess.run(
        ["git", "checkout", "-q", sha], cwd=git_repo, check=True, env=git_env
    )
    assert current_branch(git_repo) == "HEAD"


def test_repo_root_from_inside_repo(git_repo: Path):
    sub = git_repo / "sub"
    sub.mkdir()
    root = repo_root_from(sub)
    assert root is not None
    assert root.resolve() == git_repo.resolve()


def test_repo_root_from_outside_repo(tmp_path: Path):
    outside = tmp_path / "not_a_repo"
    outside.mkdir()
    assert repo_root_from(outside) is None


def test_default_base_falls_back_to_local_main(git_repo: Path):
    """No remote configured: detection falls through to the local ``main``."""
    assert default_base(git_repo) == "main"


def test_default_base_detects_local_master(tmp_path: Path, git_env):
    """A repo whose only default-ish branch is ``master`` resolves to it."""
    import subprocess

    repo = tmp_path / "old_repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, env=git_env)

    git("init", "-q", "-b", "master")
    (repo / "a.txt").write_text("x\n")
    git("add", "-A")
    git("commit", "-q", "-m", "first")
    assert default_base(repo) == "master"


def test_default_base_prefers_remote_head(tmp_path: Path, git_env):
    """When ``origin/HEAD`` is set, it wins and keeps the ``origin/`` prefix."""
    import subprocess

    upstream = tmp_path / "upstream.git"
    upstream.mkdir()

    def git(cwd, *args):
        subprocess.run(["git", *args], cwd=cwd, check=True, env=git_env)

    git(upstream, "init", "-q", "--bare", "-b", "main")

    clone = tmp_path / "clone"
    clone.mkdir()
    git(clone, "init", "-q", "-b", "main")
    (clone / "a.txt").write_text("x\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "first")
    git(clone, "remote", "add", "origin", str(upstream))
    git(clone, "push", "-q", "origin", "main")
    git(clone, "remote", "set-head", "origin", "main")

    assert default_base(clone) == "origin/main"


# ---------------------------------------------------------------------------
# Pull-request diffs via the gh CLI (subprocess stubbed — no network)
# ---------------------------------------------------------------------------

_PR_VIEW_JSON = json.dumps(
    {
        "baseRefName": "main",
        "headRefName": "feature",
        "headRefOid": "a" * 40,
        "url": "https://github.com/owner/repo/pull/5",
        "commits": [
            {"oid": "1234567890abcdef", "messageHeadline": "add the thing"},
            {"oid": "fedcba0987654321", "messageHeadline": "fix the thing"},
        ],
    }
)


def _fake_gh(monkeypatch, *, diff_out="", diff_rc=0, view_out="", view_rc=0):
    """Stub subprocess.run so `gh pr diff` and `gh pr view` return canned output."""

    def fake_run(cmd, **kwargs):
        # cmd is ["gh", "pr", "<subcommand>", ...]
        out, rc = (diff_out, diff_rc) if cmd[2] == "diff" else (view_out, view_rc)
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="x")

    monkeypatch.setattr(diff_mod.subprocess, "run", fake_run)


def test_pr_diff_fetches_diff_and_metadata(monkeypatch):
    _fake_gh(
        monkeypatch,
        diff_out="diff --git a/foo.py b/foo.py\n@@ -1 +1 @@\n-a\n+b\n",
        view_out=_PR_VIEW_JSON,
    )
    pr = pr_diff("https://github.com/owner/repo/pull/5")

    assert pr.base == "main"
    assert pr.head == "feature"
    assert pr.head_sha == "a" * 40
    assert pr.url == "https://github.com/owner/repo/pull/5"
    assert "diff --git a/foo.py" in pr.diff.diff_text
    # Commits are formatted like `git log --oneline`: short sha + subject.
    assert pr.diff.commits == ["123456789 add the thing", "fedcba098 fix the thing"]


def test_pr_diff_raises_when_gh_missing(monkeypatch):
    def boom(cmd, **kwargs):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(diff_mod.subprocess, "run", boom)
    with pytest.raises(SagaError, match="gh CLI not found"):
        pr_diff("https://github.com/owner/repo/pull/5")


def test_pr_diff_raises_on_gh_error(monkeypatch):
    _fake_gh(monkeypatch, diff_rc=1, diff_out="", view_out=_PR_VIEW_JSON)
    with pytest.raises(SagaError, match="could not fetch PR diff"):
        pr_diff("https://github.com/owner/repo/pull/999")


def test_pr_diff_raises_on_unexpected_view_output(monkeypatch):
    _fake_gh(monkeypatch, diff_out="diff --git a/x b/x\n", view_out="not json")
    with pytest.raises(SagaError, match="unexpected gh pr view output"):
        pr_diff("https://github.com/owner/repo/pull/5")


# ---------------------------------------------------------------------------
# Excluding test files
# ---------------------------------------------------------------------------


def _commit_on_feature(repo: Path, git_env: dict, files: dict, delete=(), mv=()):
    """Add one commit to ``feature``: write *files*, ``git rm`` *delete*, and
    ``git mv`` each ``(src, dst)`` in *mv*."""

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, env=git_env)

    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    for name in delete:
        git("rm", "-q", name)
    for src, dst in mv:
        git("mv", src, dst)
    git("add", "-A")
    git("commit", "-q", "-m", "more")


def test_test_patterns_drop_test_files_and_keep_the_rest(git_repo: Path, git_env):
    _commit_on_feature(
        git_repo,
        git_env,
        {
            "src/app.ts": "export const x = 1;\n",
            "src/app.spec.ts": "test('x', () => {});\n",
            "pkg/tests/test_api.py": "def test_api(): ...\n",
            "pkg/tests/helpers.py": "def helper(): ...\n",
            "web/__tests__/view.js": "it('renders');\n",
        },
    )
    full = compute_diff(git_repo, "main", "feature")

    result = exclude_tests(full)

    # In diff order (git sorts by path); helpers.py matches no convention.
    assert result.excluded == [
        "pkg/tests/test_api.py",
        "src/app.spec.ts",
        "web/__tests__/view.js",
    ]
    kept = parse_hunks(result.diff_text)
    assert [h.file_path for h in kept] == [
        "foo.py",
        "foo.py",
        "new.txt",
        "pkg/tests/helpers.py",
        "src/app.ts",
    ]
    # The kept files come through byte-for-byte.
    originals = {(h.file_path, h.body) for h in parse_hunks(full.diff_text)}
    assert {(h.file_path, h.body) for h in kept} <= originals
    assert result.commits == full.commits
    # git's --stat text still names the excluded files, so it is dropped.
    assert result.diffstat == ""


def test_exclude_matches_renames_by_new_path_and_deletions_by_old(
    git_repo: Path, git_env, monkeypatch
):
    # compute_diff runs git with the host environment; keep a host
    # diff.renames setting from changing what counts as a rename.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    (git_repo / "util.py").write_text("def u(): ...\n")
    (git_repo / "test_old.py").write_text("def test_x(): ...\n")
    (git_repo / "gone_test.go").write_text("package gone\n")
    _commit_on_feature(git_repo, git_env, {})
    _commit_on_feature(
        git_repo,
        git_env,
        {},
        delete=["gone_test.go"],
        mv=[("util.py", "test_util.py"), ("test_old.py", "old.py")],
    )

    result = exclude_tests(compute_diff(git_repo, "feature~1", "feature"))

    # Renamed into a test name → excluded (a hunk-less block, judged by its new
    # path); renamed out of one → kept. A deleted test file goes too.
    assert result.excluded == ["gone_test.go", "test_util.py"]
    assert "rename to old.py" in result.diff_text


def test_exclude_catches_test_files_with_quoted_paths(
    git_repo: Path, git_env, monkeypatch
):
    """Git C-quotes non-ASCII paths by default (``core.quotePath``); the quoting
    must not hide a test file — new, deleted, or renamed (a hunk-less block)."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")  # default quotePath
    (git_repo / "gòne_test.go").write_text("package gone\n")
    (git_repo / "old_test.go").write_text("package old\n")
    _commit_on_feature(git_repo, git_env, {})
    _commit_on_feature(
        git_repo,
        git_env,
        {"café/test_api.py": "def test_api(): ...\n", "café/api.py": "x = 1\n"},
        delete=["gòne_test.go"],
        mv=[("old_test.go", "nëw_test.go")],
    )
    full = compute_diff(git_repo, "feature~1", "feature")
    assert '"b/caf\\303\\251/test_api.py"' in full.diff_text  # really quoted

    result = exclude_tests(full)

    assert sorted(result.excluded) == [
        "café/test_api.py",
        "gòne_test.go",
        "nëw_test.go",
    ]
    assert [h.file_path for h in parse_hunks(result.diff_text)] == ["café/api.py"]


def test_exclude_without_a_test_file_returns_the_diff_untouched(git_repo: Path):
    full = compute_diff(git_repo, "main", "feature")
    assert exclude_tests(full) is full


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_model.py",
        "saga/model_test.py",
        "tests/conftest.py",
        "src/app.spec.ts",
        "src/app.test.tsx",
        "src/lib.test.mjs",
        # A test directory takes everything under it, at any depth.
        "web/__tests__/deep/view.js",
        "src/__mocks__/fs.js",
        "src/__snapshots__/view.test.js.snap",
        "pkg/server_test.go",
        "spec/models/user_spec.rb",
        "src/test/java/com/x/UserServiceTest.java",
        "Tests/AppTests.swift",
        "test/app_test.exs",
    ],
)
def test_test_paths_cover_common_conventions(path):
    assert _is_test_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "saga/model.py",
        "src/app.ts",
        "docs/openapi.spec.yaml",
        "tests/helpers.py",
        "django/test/client.py",
        "scripts/test.sh",
        "src/testing.py",
        "latest_tests.py",
        # Case-sensitive, like git on Linux.
        "Test_model.py",
    ],
)
def test_test_paths_leave_ordinary_code_alone(path):
    assert not _is_test_path(path)


def test_diff_result_defaults_to_nothing_excluded():
    assert DiffResult(diff_text="", commits=[], diffstat="").excluded == []
