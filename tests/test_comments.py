"""Tests for the comments core: the GitHub review payload builder, the agent
view, envelope resolution from a saga HTML file, and the ``gh``-backed publish
path.

The publish path is covered by faking ``gh`` at the ``subprocess.run`` seam, the
way ``test_diff.py`` already does for ``gh pr diff``. ``git`` is still never
faked — real throwaway repos, via the ``git_repo`` fixture — but ``gh`` is a
different thing: leaving it untested left the publish path's error mapping (and
the server guard standing in front of it) unverified."""

import json
import subprocess

import pytest

import saga.comments as comments_mod
from saga import comments_block
from saga.comments import (
    agent_view,
    build_review_payload,
    create_github_review,
    push,
    read,
    resolve,
)
from saga.model import SagaError


def _rec(id, path, line, side, body, updated=1, deleted=None):
    return {
        "id": id,
        "path": path,
        "line": line,
        "side": side,
        "body": body,
        "updatedAt": updated,
        "deletedAt": deleted,
    }


ENV = {
    "schema": 1,
    "sagaId": "a1b2c3d4",
    "updatedAt": 10,
    "overall": {"body": "Overall this is solid.", "updatedAt": 10, "deletedAt": None},
    "file": [_rec("f1", "calc.py", 1, "RIGHT", "Mixes concerns.")],
    "inline": [
        _rec("i1", "calc.py", 2, "RIGHT", "Clarify this comment."),
        _rec("i2", "calc.py", 9, "LEFT", "Why removed?"),
    ],
}


def _saga_doc(env: dict, branch: str = "feature", base: str = "main") -> str:
    """A saga-shaped document: the embedded block plus a __sagaData line, so
    both the envelope and its branch/base metadata are recoverable."""
    return (
        "<!DOCTYPE html>\n<body>\n"
        f"{comments_block.render_block(env)}\n"
        "<script>\n"
        f'window.__sagaData = {{"branch":"{branch}","base":"{base}"}};\n'
        "</script>\n</body>\n"
    )


# --- build_review_payload -------------------------------------------------


def test_payload_has_body_and_all_comments():
    payload = build_review_payload(ENV)
    assert payload["body"] == "Overall this is solid."
    assert len(payload["comments"]) == 3  # two inline + one file-anchored note


def test_payload_never_sets_event_so_review_is_pending():
    assert "event" not in build_review_payload(ENV)


def test_inline_comments_map_path_line_side_body():
    inline = [
        c
        for c in build_review_payload(ENV)["comments"]
        if not c["body"].startswith("**File-level")
    ]
    assert {
        "path": "calc.py",
        "line": 2,
        "side": "RIGHT",
        "body": "Clarify this comment.",
    } in inline
    assert {
        "path": "calc.py",
        "line": 9,
        "side": "LEFT",
        "body": "Why removed?",
    } in inline


def test_file_comment_anchored_and_prefixed():
    note = next(
        c
        for c in build_review_payload(ENV)["comments"]
        if c["body"].startswith("**File-level")
    )
    assert note["path"] == "calc.py"
    assert note["line"] == 1 and note["side"] == "RIGHT"
    assert note["body"] == "**File-level note:** Mixes concerns."


def test_file_comment_without_anchor_defaults_to_line_1():
    env = {"file": [{"id": "f", "path": "a.py", "body": "note"}], "inline": []}
    note = build_review_payload(env)["comments"][0]
    assert note["line"] == 1 and note["side"] == "RIGHT"


def test_inline_side_defaults_to_right():
    env = {"inline": [{"id": "i", "path": "a.py", "line": 5, "body": "x"}], "file": []}
    assert build_review_payload(env)["comments"][0]["side"] == "RIGHT"


def test_empty_envelope_yields_empty_payload():
    assert build_review_payload(comments_block.empty_envelope("x")) == {}


def test_overall_only_omits_comments():
    env = {
        "overall": {"body": "just a note", "deletedAt": None},
        "file": [],
        "inline": [],
    }
    assert build_review_payload(env) == {"body": "just a note"}


def test_tombstoned_comments_are_skipped():
    env = {
        "overall": {"body": "gone", "deletedAt": 3},
        "file": [_rec("f1", "a.py", 1, "RIGHT", "gone too", deleted=3)],
        "inline": [
            _rec("i1", "a.py", 2, "RIGHT", "kept"),
            _rec("i2", "a.py", 3, "RIGHT", "removed", deleted=4),
        ],
    }
    payload = build_review_payload(env)
    assert "body" not in payload
    assert len(payload["comments"]) == 1
    assert payload["comments"][0]["body"] == "kept"


def test_blank_bodies_are_skipped():
    env = {
        "overall": {"body": "   ", "deletedAt": None},
        "inline": [_rec("i", "a.py", 1, "RIGHT", "  ")],
        "file": [_rec("f", "a.py", 1, "RIGHT", "\n\t ")],
    }
    assert build_review_payload(env) == {}


# --- agent_view -----------------------------------------------------------


def test_agent_view_filters_tombstones_and_carries_meta():
    env = {
        "overall": {"body": "keep", "deletedAt": None},
        "file": [_rec("f1", "a.py", 1, "RIGHT", "gone", deleted=2)],
        "inline": [_rec("i1", "a.py", 2, "RIGHT", "keep")],
    }
    view = agent_view(env, {"branch": "feat", "base": "main"})
    assert view["branch"] == "feat" and view["base"] == "main"
    assert view["overall"]["body"] == "keep"
    assert view["file"] == []
    assert len(view["inline"]) == 1


def test_agent_view_drops_deleted_overall():
    env = {"overall": {"body": "gone", "deletedAt": 9}, "file": [], "inline": []}
    assert agent_view(env)["overall"] is None


def test_agent_view_carries_agent_status_and_reply():
    inline = _rec("i1", "a.py", 2, "RIGHT", "keep")
    inline["status"], inline["reply"] = "addressed", "done"
    env = {
        "overall": {
            "body": "ok",
            "deletedAt": None,
            "status": "addressed",
            "reply": "r",
        },
        "file": [],
        "inline": [inline],
    }
    view = agent_view(env)
    assert view["overall"]["status"] == "addressed"
    assert view["overall"]["reply"] == "r"
    assert view["inline"][0]["status"] == "addressed"
    assert view["inline"][0]["reply"] == "done"


# --- resolve --------------------------------------------------------------


def test_resolve_reads_envelope_and_meta_from_html(tmp_path):
    path = tmp_path / "saga.html"
    path.write_text(_saga_doc(ENV))
    env, meta = resolve(path)
    assert env["overall"]["body"] == "Overall this is solid."
    assert meta["branch"] == "feature" and meta["base"] == "main"


def test_resolve_missing_html_errors(tmp_path):
    with pytest.raises(SagaError, match="no saga file at"):
        resolve(tmp_path / "nope.html")


def test_resolve_html_without_block_errors(tmp_path):
    path = tmp_path / "plain.html"
    path.write_text("<html>no block</html>")
    with pytest.raises(SagaError, match="not a saga with a comments block"):
        resolve(path)


# --- push / read (no-network paths) ---------------------------------------


def test_push_no_comments_reports_nothing_to_push(tmp_path, capsys):
    path = tmp_path / "saga.html"
    path.write_text(_saga_doc(comments_block.empty_envelope("deadbeef")))
    rc = push(path, tmp_path)
    assert rc == 0
    assert "No comments to push" in capsys.readouterr().err


def test_read_emits_agent_json_from_html(tmp_path, capsys):
    path = tmp_path / "saga.html"
    path.write_text(_saga_doc(ENV))
    rc = read(path)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["overall"]["body"] == "Overall this is solid."
    assert out["branch"] == "feature"
    assert len(out["inline"]) == 2


# --- create_github_review (gh faked at the subprocess seam) ----------------

_PR_VIEW_JSON = json.dumps({"number": 7, "url": "https://github.com/o/r/pull/7"})


def _fake_gh(monkeypatch, *, view_out=_PR_VIEW_JSON, view_rc=0, api_rc=0, api_err=""):
    """Stub subprocess.run so `gh pr view` and `gh api` return canned results.

    Returns the list of invocations — argv plus stdin — so a test can assert on
    the exact command, on the payload that went over the wire, and on gh not
    being reached at all.
    """
    calls: list[dict] = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        if cmd[1] == "api":
            return subprocess.CompletedProcess(cmd, api_rc, stdout="{}", stderr=api_err)
        return subprocess.CompletedProcess(
            cmd, view_rc, stdout=view_out, stderr="no pull requests found"
        )

    monkeypatch.setattr(comments_mod.subprocess, "run", fake_run)
    return calls


def test_review_is_posted_as_one_pending_review(monkeypatch, tmp_path):
    """One `gh api` POST carrying the whole payload — the pure builder's output
    reaches the wire unchanged, and the summary names the PR and the count."""
    calls = _fake_gh(monkeypatch)
    summary = create_github_review(tmp_path, ENV, {"branch": "feature"})

    api = next(c for c in calls if c["cmd"][1] == "api")
    assert api["cmd"] == [
        "gh",
        "api",
        "--method",
        "POST",
        "repos/{owner}/{repo}/pulls/7/reviews",
        "--input",
        "-",
    ]
    assert json.loads(api["input"]) == build_review_payload(ENV)
    assert "PR #7" in summary and "3 comments" in summary
    assert "https://github.com/o/r/pull/7/files" in summary


def test_pr_lookup_targets_the_saga_branch(monkeypatch, tmp_path):
    calls = _fake_gh(monkeypatch)
    create_github_review(tmp_path, ENV, {"branch": "feature"})
    assert calls[0]["cmd"] == ["gh", "pr", "view", "feature", "--json", "number,url"]


def test_pr_lookup_without_a_branch_falls_back_to_the_current_one(
    monkeypatch, tmp_path
):
    """No branch in the saga metadata ⇒ no branch argument, so gh resolves the
    checked-out branch itself."""
    calls = _fake_gh(monkeypatch)
    create_github_review(tmp_path, ENV, {})
    assert calls[0]["cmd"] == ["gh", "pr", "view", "--json", "number,url"]


def test_summary_pluralizes_the_comment_count(monkeypatch, tmp_path):
    _fake_gh(monkeypatch)
    one = {"inline": [_rec("i", "a.py", 1, "RIGHT", "just one")], "file": []}
    assert "(1 comment)" in create_github_review(tmp_path, one, {})
    assert "(3 comments)" in create_github_review(tmp_path, ENV, {})


def test_an_empty_envelope_never_reaches_gh(monkeypatch, tmp_path):
    """Nothing to say ⇒ no PR lookup and no review; publishing must be a no-op."""
    calls = _fake_gh(monkeypatch)
    summary = create_github_review(tmp_path, comments_block.empty_envelope("x"), {})
    assert summary == "No comments to push."
    assert calls == []


def test_no_open_pr_names_the_branch_in_the_error(monkeypatch, tmp_path):
    _fake_gh(monkeypatch, view_rc=1)
    with pytest.raises(SagaError, match=r"open PR for branch 'feature'"):
        create_github_review(tmp_path, ENV, {"branch": "feature"})


def test_no_open_pr_without_a_branch_says_current_branch(monkeypatch, tmp_path):
    _fake_gh(monkeypatch, view_rc=1)
    with pytest.raises(SagaError, match="the current branch"):
        create_github_review(tmp_path, ENV, {})


def test_unparseable_pr_view_output_raises(monkeypatch, tmp_path):
    _fake_gh(monkeypatch, view_out="not json")
    with pytest.raises(SagaError, match="unexpected gh pr view output"):
        create_github_review(tmp_path, ENV, {})


def test_pr_view_output_missing_the_number_raises(monkeypatch, tmp_path):
    _fake_gh(monkeypatch, view_out=json.dumps({"url": "https://example/pull/1"}))
    with pytest.raises(SagaError, match="unexpected gh pr view output"):
        create_github_review(tmp_path, ENV, {})


def test_gh_api_failure_surfaces_githubs_stderr(monkeypatch, tmp_path):
    """GitHub rejects a comment whose line isn't in the diff; the reviewer needs
    to see why, so stderr is carried into the message rather than swallowed."""
    _fake_gh(monkeypatch, api_rc=1, api_err="HTTP 422: line must be part of the diff\n")
    with pytest.raises(SagaError, match="line must be part of the diff"):
        create_github_review(tmp_path, ENV, {})


def test_missing_gh_binary_raises_a_readable_error(monkeypatch, tmp_path):
    """gh absent is the first thing a new user hits, and it surfaces on the PR
    lookup — the very first gh call — not on the review POST."""

    def boom(cmd, **kwargs):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(comments_mod.subprocess, "run", boom)
    with pytest.raises(SagaError, match="gh CLI not found"):
        create_github_review(tmp_path, ENV, {})


def test_gh_runs_inside_the_target_repo(monkeypatch, tmp_path):
    """cwd is what makes `{owner}/{repo}` resolve, so it must be the repo root —
    not saga's working directory."""
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cwd"] = kwargs["cwd"]
        return subprocess.CompletedProcess(cmd, 0, stdout=_PR_VIEW_JSON, stderr="")

    monkeypatch.setattr(comments_mod.subprocess, "run", fake_run)
    create_github_review(tmp_path, ENV, {})
    assert seen["cwd"] == tmp_path


# --- push, over the faked gh ----------------------------------------------


def test_push_reports_the_summary_and_leaves_the_pr_closed(
    monkeypatch, tmp_path, capsys
):
    calls = _fake_gh(monkeypatch)
    path = tmp_path / "saga.html"
    path.write_text(_saga_doc(ENV))
    assert push(path, tmp_path) == 0
    assert "PR #7" in capsys.readouterr().err
    assert not any("--web" in c["cmd"] for c in calls)


def test_push_web_opens_the_pr_after_pushing(monkeypatch, tmp_path):
    calls = _fake_gh(monkeypatch)
    path = tmp_path / "saga.html"
    path.write_text(_saga_doc(ENV))
    assert push(path, tmp_path, web=True) == 0
    assert ["gh", "pr", "view", "feature", "--web"] in [c["cmd"] for c in calls]


def test_push_web_without_a_branch_cannot_open_the_pr(monkeypatch, tmp_path):
    """`gh pr view --web` needs a branch; with no metadata there is nothing to
    open, so the push still succeeds and simply skips it."""
    calls = _fake_gh(monkeypatch)
    path = tmp_path / "saga.html"
    path.write_text(_saga_doc(ENV, branch=""))
    assert push(path, tmp_path, web=True) == 0
    assert not any("--web" in c["cmd"] for c in calls)
