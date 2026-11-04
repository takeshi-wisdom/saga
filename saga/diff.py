"""Diff computation for a saga, from local git refs or a GitHub PR.

``compute_diff`` builds the diff of a head ref against a base ref purely from
git — no checkout, no working-tree changes. ``pr_diff`` fetches the same shape
for a pull request through the ``gh`` CLI. Stdlib + the ``git``/``gh`` CLIs only.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import IO
from urllib.parse import urlsplit

from .generated import ReadHead, generated_paths
from .model import SagaError, split_files


@dataclass
class DiffResult:
    """The computed diff of a ref against a base: text, commit list, diffstat.

    ``excluded_tests`` and ``excluded_generated`` list the files
    ``exclude_files`` dropped from ``diff_text`` — still part of the change,
    just left out of the saga — so generation can tell the model they exist and
    the page can say so.
    """

    diff_text: str
    commits: list[str]
    diffstat: str
    excluded_tests: list[str] = field(default_factory=list)
    excluded_generated: list[str] = field(default_factory=list)


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        cwd=repo_root,
    )


def compute_diff(repo_root: Path, base: str, ref: str) -> DiffResult:
    """Compute the diff of *ref* against *base* purely from refs (no checkout).

    ``git diff base...ref`` is a symmetric-difference diff, so it never touches
    the working tree and works for any local ref, not just the checked-out
    branch.
    """
    diff_result = _git(repo_root, "diff", f"{base}...{ref}")
    if diff_result.returncode != 0:
        raise RuntimeError(f"git diff failed: {diff_result.stderr.strip()}")

    log_result = _git(repo_root, "log", "--oneline", f"{base}..{ref}")
    commits = (
        log_result.stdout.strip().splitlines() if log_result.returncode == 0 else []
    )

    stat_result = _git(repo_root, "diff", "--stat", f"{base}...{ref}")
    diffstat = stat_result.stdout.strip() if stat_result.returncode == 0 else ""

    return DiffResult(
        diff_text=diff_result.stdout,
        commits=commits,
        diffstat=diffstat,
    )


# Common test-file conventions. Each pattern is a glob matched against every
# segment of a path, so a file name matches at any depth and a directory name
# (the ``__*__`` Jest/syrupy entries) takes everything under it. Plain
# ``tests/``/``test/`` directories are deliberately absent: some projects ship
# real code there (e.g. ``django/test/``), so a helper or fixture under one stays
# in the saga, folded into the chapter of the code it supports.
_JS_EXTS = ("js", "jsx", "mjs", "cjs", "ts", "tsx", "mts", "cts")
_TEST_PATTERNS: tuple[str, ...] = (
    # Python (pytest, unittest)
    "test_*.py",
    "*_test.py",
    "conftest.py",
    # JavaScript / TypeScript (Jest, Vitest, Mocha, Jasmine, Playwright)
    *(f"*.{kind}.{ext}" for kind in ("test", "spec") for ext in _JS_EXTS),
    "__tests__",
    "__mocks__",
    "__snapshots__",
    # Go
    "*_test.go",
    # Ruby (RSpec, Minitest)
    "*_spec.rb",
    "*_test.rb",
    # JVM (JUnit), .NET, PHP (PHPUnit), Swift (XCTest)
    "*Test.java",
    "*Tests.java",
    "*Test.kt",
    "*Tests.kt",
    "*Test.cs",
    "*Tests.cs",
    "*Test.php",
    "*Tests.swift",
    # Elixir, Dart
    "*_test.exs",
    "*_test.dart",
)


def _is_test_path(path: str) -> bool:
    """Whether some segment of *path* matches a test pattern (case-sensitive)."""
    return any(
        fnmatchcase(part, pattern)
        for part in path.split("/")
        for pattern in _TEST_PATTERNS
    )


def exclude_files(diff: DiffResult, read_head: ReadHead) -> DiffResult:
    """*diff* without its test and generated files, which a saga always leaves
    out.

    Test files match ``_TEST_PATTERNS``; generated files are the ones GitHub
    collapses in a pull request (see ``saga.generated``), judged from files
    *read_head* reads at the head commit. Whole files go — every hunk, plus
    renames and mode-only changes — and their paths are recorded in
    ``excluded_tests``/``excluded_generated``. A file is judged by the path the
    page shows (the new side; the old one for a deletion). Git's ``diffstat``
    text can't be filtered reliably (it abbreviates long paths), so it is
    dropped once anything is excluded, as ``pr_diff`` leaves it empty.
    """
    files = split_files(diff.diff_text)
    tests = {path for path, _ in files if _is_test_path(path)}
    generated = generated_paths(
        [path for path, _ in files if path not in tests], read_head
    )
    dropped = tests | generated
    if not dropped:
        return diff
    return DiffResult(
        diff_text="".join(block for path, block in files if path not in dropped),
        commits=diff.commits,
        diffstat="",
        excluded_tests=[path for path, _ in files if path in tests],
        excluded_generated=[path for path, _ in files if path in generated],
    )


def read_local_files(
    repo_root: Path, rev: str, paths: list[str], limit: int | None = None
) -> dict[str, bytes | None]:
    """At most *limit* bytes (all, for ``None``) of each of *paths* at *rev*,
    read through one ``git cat-file --batch``.

    Objects stream through one at a time and only the kept bytes are held, so
    a large file costs no more memory than *limit*. A path that is not a file
    at *rev* (deleted, absent, a directory) maps to ``None``.
    """
    files: dict[str, bytes | None] = dict.fromkeys(paths)
    # The batch protocol is line-based, so a path with a newline can't be asked.
    asked = [p for p in paths if "\n" not in p]
    if not asked:
        return files
    with subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=repo_root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        assert proc.stdin and proc.stdout and proc.stderr
        try:
            for path in asked:
                # Ask for one object and read all of its answer before the
                # next: cat-file flushes after each, so neither side blocks.
                proc.stdin.write(f"{rev}:{path}\n".encode())
                proc.stdin.flush()
                line = proc.stdout.readline()
                if not line:
                    break  # git exited; its error is reported below
                # An object comes back as "<oid> <type> <size>\n<contents>\n";
                # anything else ("<what was asked> missing", which may hold
                # spaces) is one line.
                header = line.rstrip(b"\n").split(b" ")
                if len(header) != 3 or not header[2].isdigit():
                    continue
                size = int(header[2])
                keep = size if limit is None else min(size, limit)
                data = proc.stdout.read(keep)
                _skip(proc.stdout, size - keep + 1)  # the rest, and its newline
                if header[1] == b"blob":
                    files[path] = data
            proc.stdin.close()
        except BrokenPipeError:
            pass  # git exited; its error is reported below
        stderr = proc.stderr.read()
        if proc.wait() != 0:
            raise SagaError(f"could not read files at {rev}: {stderr.decode().strip()}")
    return files


def _skip(stream: IO[bytes], n: int) -> None:
    """Read and drop *n* bytes of *stream*, a chunk at a time."""
    while n > 0:
        chunk = stream.read(min(n, 1 << 16))
        if not chunk:
            return
        n -= len(chunk)


def rev_parse(repo_root: Path, ref: str) -> str:
    """Return the full SHA *ref* resolves to, or ``""`` if it does not resolve."""
    result = _git(repo_root, "rev-parse", ref)
    return result.stdout.strip() if result.returncode == 0 else ""


def current_branch(repo_root: Path) -> str:
    """The checked-out branch name, or ``"HEAD"`` when detached."""
    result = _git(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
    name = result.stdout.strip() if result.returncode == 0 else ""
    return name or "HEAD"


def default_base(repo_root: Path) -> str:
    """Best guess at the repo's default base ref, preferring the remote's.

    Tries the remote's recorded HEAD (``git symbolic-ref`` on
    ``refs/remotes/origin/HEAD``, e.g. ``origin/main``), then the first of a few
    common candidates that actually resolves, and finally falls back to
    ``"main"``. All local — no network access.
    """
    head = _git(repo_root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if head.returncode == 0 and head.stdout.strip():
        return head.stdout.strip()

    for candidate in ("origin/main", "origin/master", "main", "master"):
        if rev_parse(repo_root, candidate):
            return candidate

    return "main"


def repo_root_from(path: Path) -> Path | None:
    """The git top-level containing *path*, or ``None`` if not in a repo."""
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        cwd=path,
    )
    return Path(result.stdout.strip()) if result.returncode == 0 else None


# ---------------------------------------------------------------------------
# Pull-request diffs (via the ``gh`` CLI)
# ---------------------------------------------------------------------------

# Metadata gh returns for a PR: the base/head branch names, the head commit, the
# commit list, and the canonical URL.
_PR_VIEW_FIELDS = "baseRefName,headRefName,headRefOid,commits,url"


@dataclass
class PRDiff:
    """A pull request's diff plus the identity a saga needs, fetched from GitHub."""

    diff: DiffResult
    base: str
    head: str
    head_sha: str
    url: str


def _gh(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the ``gh`` CLI (mirrors ``_git``); cwd is the current directory.

    A full PR URL is self-contained, so no repo checkout is needed; a bare PR
    number or branch resolves against the repo the command is run from.
    """
    return subprocess.run(["gh", *args], capture_output=True, text=True)


# Files per GraphQL request when reading a PR's files.
_GRAPHQL_BATCH = 100


def read_pr_files(
    pr_url: str, rev: str, paths: list[str], limit: int | None = None
) -> dict[str, bytes | None]:
    """At most *limit* bytes (all, for ``None``) of each of *paths* at *rev* in
    *pr_url*'s repository, read through GitHub's GraphQL API (no checkout), a
    batch of files per request. GitHub truncates a large blob's text itself
    (``Blob.isTruncated``), so a batch's response stays bounded too.

    A path that is not a file at *rev* (deleted, absent, a directory) — or is
    binary, which GitHub returns no text for — maps to ``None``.
    """
    url = urlsplit(pr_url)
    host = url.hostname or "github.com"
    owner, name = url.path.strip("/").split("/")[:2]
    files: dict[str, bytes | None] = dict.fromkeys(paths)
    for start in range(0, len(paths), _GRAPHQL_BATCH):
        batch = paths[start : start + _GRAPHQL_BATCH]
        texts = _graphql_texts(host, owner, name, [f"{rev}:{p}" for p in batch])
        for path, text in zip(batch, texts, strict=True):
            files[path] = text.encode()[:limit] if text is not None else None
    return files


def _graphql_texts(
    host: str, owner: str, name: str, expressions: list[str]
) -> list[str | None]:
    """The text of each git object expression (``"<rev>:<path>"``) in the
    repository, in one GraphQL request — ``None`` where there is no file, or a
    binary one.

    GitHub answers an absent path with ``null`` and no error, so any error —
    even beside partial data — is a failed read, raised as ``SagaError``: a
    ``null`` it left behind must not pass for an absent file (a ``.gitattributes``
    read that failed would silently drop its overrides).
    """
    # A JSON string is a valid GraphQL string literal.
    fields = " ".join(
        f"f{i}: object(expression: {json.dumps(e, ensure_ascii=False)})"
        " { ... on Blob { text } }"
        for i, e in enumerate(expressions)
    )
    query = (
        "query($owner: String!, $name: String!) "
        f"{{ repository(owner: $owner, name: $name) {{ {fields} }} }}"
    )
    try:
        result = _gh(
            *("api", "graphql", "--hostname", host),
            *("-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"),
        )
    except FileNotFoundError as e:
        raise SagaError("gh CLI not found.") from e
    try:
        payload = json.loads(result.stdout)
        repo = payload["data"]["repository"]
        blobs = [repo[f"f{i}"] for i in range(len(expressions))]
        failed = result.returncode != 0 or bool(payload.get("errors"))
    except (json.JSONDecodeError, KeyError, TypeError):
        failed = True
    if failed:
        detail = result.stderr.strip() or result.stdout.strip()
        raise SagaError(f"could not read the PR's files: {detail}")
    return [(blob or {}).get("text") for blob in blobs]


def pr_diff(pr: str) -> PRDiff:
    """Fetch a pull request's diff and metadata through the ``gh`` CLI.

    *pr* is anything ``gh`` accepts — most usefully a full PR URL, which works
    from any directory. Raises ``SagaError`` if ``gh`` is missing or the PR
    cannot be read (not found, no access, not authenticated).
    """
    try:
        diff_result = _gh("pr", "diff", pr)
        view_result = _gh("pr", "view", pr, "--json", _PR_VIEW_FIELDS)
    except FileNotFoundError as e:
        raise SagaError(
            "gh CLI not found. Install the GitHub CLI and authenticate "
            "(https://cli.github.com), or generate from local refs instead."
        ) from e

    if diff_result.returncode != 0:
        raise SagaError(f"could not fetch PR diff: {diff_result.stderr.strip()}")
    if view_result.returncode != 0:
        raise SagaError(f"could not fetch PR details: {view_result.stderr.strip()}")

    try:
        meta = json.loads(view_result.stdout)
        # Mirror `git log --oneline`: short sha + subject, oldest-first as gh returns.
        commits = [
            f"{c['oid'][:9]} {c['messageHeadline']}" for c in meta.get("commits", [])
        ]
        return PRDiff(
            diff=DiffResult(diff_text=diff_result.stdout, commits=commits, diffstat=""),
            base=meta["baseRefName"],
            head=meta["headRefName"],
            head_sha=meta["headRefOid"],
            url=meta["url"],
        )
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        raise SagaError(f"unexpected gh pr view output: {e}") from e
