"""Tests for the CLI entry point: argument handling, repo detection, intent
loading, browser opening, subcommand dispatch, and error-to-exit-code mapping.
The LLM/render layers are stubbed — generation itself is covered in
test_generate.py. The Typer app is driven through Typer's CliRunner, which
reports the process exit code."""

import json
import stat
import tempfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

import saga.cli as cli
from saga import comments_block
from saga.cli import app
from saga.model import Chapter, Saga, SagaError

runner = CliRunner()


@pytest.fixture
def stub_pipeline(monkeypatch):
    """Stub generate() and render() and capture the args they were called with."""
    calls = {}

    def fake_generate(
        diff, *, base, head, commit_sha, model, intent=None, retries=2, on_retry=None
    ):
        calls["generate"] = dict(
            diff=diff,
            base=base,
            head=head,
            commit_sha=commit_sha,
            model=model,
            intent=intent,
            retries=retries,
            on_retry=on_retry,
        )
        return Saga(
            branch=head,
            base=base,
            commit_sha=commit_sha or "abc",
            chapters=[Chapter(id="c1", title="t", summary="s", narration="n")],
        )

    def fake_render(saga, diff, file_links=None):
        calls["render"] = dict(saga=saga, diff=diff, file_links=file_links)
        return "<html>saga</html>"

    monkeypatch.setattr(cli, "generate", fake_generate)
    monkeypatch.setattr(cli, "render", fake_render)
    # Never actually open a browser during tests.
    monkeypatch.setattr(cli.webbrowser, "open", lambda *a, **k: True)
    return calls


def test_main_happy_path_writes_output(git_repo: Path, tmp_path: Path, stub_pipeline):
    out = tmp_path / "saga.html"
    result = runner.invoke(
        app,
        [
            "--repo",
            str(git_repo),
            "--base",
            "main",
            "--head",
            "feature",
            "-o",
            str(out),
            "--no-open",
        ],
    )
    assert result.exit_code == 0
    assert out.read_text() == "<html>saga</html>"
    assert stub_pipeline["generate"]["base"] == "main"
    assert stub_pipeline["generate"]["head"] == "feature"
    assert stub_pipeline["generate"]["intent"] is None


def test_main_local_file_links_use_editor_scheme(
    git_repo: Path, tmp_path, stub_pipeline, monkeypatch
):
    """A local saga links each path to the file, opened in the reader's editor."""
    monkeypatch.setenv("EDITOR", "/usr/local/bin/code --wait")
    monkeypatch.delenv("VISUAL", raising=False)
    result = runner.invoke(
        app, ["--repo", str(git_repo), "-o", str(tmp_path / "o.html"), "--no-open"]
    )
    assert result.exit_code == 0
    fl = stub_pipeline["render"]["file_links"]
    assert fl == {"type": "local", "root": str(git_repo), "scheme": "vscode"}


def test_main_unknown_editor_falls_back_to_file_scheme(
    git_repo: Path, tmp_path, stub_pipeline, monkeypatch
):
    """A terminal/unrecognised $EDITOR can't be opened from a browser, so file://."""
    monkeypatch.setenv("EDITOR", "vim")
    monkeypatch.delenv("VISUAL", raising=False)
    result = runner.invoke(
        app, ["--repo", str(git_repo), "-o", str(tmp_path / "o.html"), "--no-open"]
    )
    assert result.exit_code == 0
    assert stub_pipeline["render"]["file_links"]["scheme"] == "file"


def test_main_resolves_head_from_current_branch(
    git_repo: Path, tmp_path, stub_pipeline
):
    """With the default --head HEAD, the checked-out branch name is resolved."""
    result = runner.invoke(
        app, ["--repo", str(git_repo), "-o", str(tmp_path / "o.html"), "--no-open"]
    )
    assert result.exit_code == 0
    assert stub_pipeline["generate"]["head"] == "feature"


def test_main_auto_detects_base_when_omitted(git_repo: Path, tmp_path, stub_pipeline):
    """With no --base, the base is detected (local main here) rather than assumed."""
    result = runner.invoke(
        app, ["--repo", str(git_repo), "-o", str(tmp_path / "o.html"), "--no-open"]
    )
    assert result.exit_code == 0
    assert stub_pipeline["generate"]["base"] == "main"


def test_main_reads_intent_file(git_repo: Path, tmp_path, stub_pipeline):
    intent = tmp_path / "intent.md"
    intent.write_text("Do the thing.")
    result = runner.invoke(
        app,
        [
            "--repo",
            str(git_repo),
            "--intent",
            str(intent),
            "-o",
            str(tmp_path / "o.html"),
            "--no-open",
        ],
    )
    assert result.exit_code == 0
    assert stub_pipeline["generate"]["intent"] == "Do the thing."


def test_main_missing_intent_file_errors(git_repo: Path, tmp_path, stub_pipeline):
    result = runner.invoke(
        app,
        [
            "--repo",
            str(git_repo),
            "--intent",
            str(tmp_path / "nope.md"),
            "-o",
            str(tmp_path / "o.html"),
            "--no-open",
        ],
    )
    assert result.exit_code == 1
    assert "could not read intent file" in result.output


def test_main_not_a_git_repo_errors(tmp_path: Path, stub_pipeline):
    outside = tmp_path / "plain"
    outside.mkdir()
    result = runner.invoke(
        app, ["--repo", str(outside), "-o", str(tmp_path / "o.html"), "--no-open"]
    )
    assert result.exit_code == 1
    assert "not inside a git repository" in result.output


def test_main_saga_error_maps_to_exit_1(git_repo: Path, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise SagaError("no reviewable hunks")

    monkeypatch.setattr(cli, "generate", boom)
    result = runner.invoke(
        app, ["--repo", str(git_repo), "-o", str(tmp_path / "o.html"), "--no-open"]
    )
    assert result.exit_code == 1
    assert "no reviewable hunks" in result.output


def test_main_opens_browser_by_default(
    git_repo: Path, tmp_path, stub_pipeline, monkeypatch
):
    opened = []
    monkeypatch.setattr(cli.webbrowser, "open", lambda uri: opened.append(uri))
    out = tmp_path / "o.html"
    result = runner.invoke(app, ["--repo", str(git_repo), "-o", str(out)])
    assert result.exit_code == 0
    assert opened and opened[0].startswith("file://")


def test_every_run_announces_its_version_on_stderr(tmp_path, monkeypatch):
    """The banner is on stderr so `comments read` JSON on stdout stays clean."""
    from importlib.metadata import version as package_version

    served = []
    monkeypatch.setattr(cli, "serve_saga", lambda f, **k: served.append(f))
    result = runner.invoke(app, ["serve", str(tmp_path / "saga.html")])
    assert result.exit_code == 0
    assert f"saga {package_version('saga-cli')}" in result.stderr
    assert result.stdout == ""


def test_version_flag_prints_version_and_exits():
    """--version reports the installed version and exits before any generation."""
    from importlib.metadata import version as package_version

    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"saga {package_version('saga-cli')}"


def test_main_pr_url_uses_pr_metadata(tmp_path, stub_pipeline, monkeypatch):
    """A PR URL routes through gh (stubbed) and its base/head/sha drive the saga —
    no local repo is consulted."""
    from saga.diff import DiffResult, PRDiff

    pr = PRDiff(
        diff=DiffResult(diff_text="d", commits=["c"], diffstat=""),
        base="release",
        head="fix-branch",
        head_sha="f" * 40,
        url="https://github.com/o/r/pull/9",
    )
    captured = {}

    def fake_pr_diff(target):
        captured["target"] = target
        return pr

    monkeypatch.setattr(cli, "pr_diff", fake_pr_diff)

    out = tmp_path / "o.html"
    # Options after the positional URL must parse (`saga <url> --model …`).
    result = runner.invoke(
        app,
        [
            "https://github.com/o/r/pull/9",
            "--model",
            "openai/gpt-4o",
            "-o",
            str(out),
            "--no-open",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["target"] == "https://github.com/o/r/pull/9"
    g = stub_pipeline["generate"]
    assert g["base"] == "release"
    assert g["head"] == "fix-branch"
    assert g["commit_sha"] == "f" * 40
    assert g["model"] == "openai/gpt-4o"
    assert out.read_text() == "<html>saga</html>"
    # No local checkout, so file paths link to the file on GitHub at the head sha.
    assert stub_pipeline["render"]["file_links"] == {
        "type": "github",
        "base": "https://github.com/o/r/blob/" + "f" * 40,
    }


def _commit_files(repo: Path, files: dict[str, str]) -> None:
    """Commit *files* onto the fixture's ``feature`` branch."""
    import subprocess

    for name, text in files.items():
        (repo / name).write_text(text)
    env = {
        "GIT_AUTHOR_NAME": "T",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "T",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "PATH": __import__("os").environ["PATH"],
    }
    for args in (["add", "-A"], ["commit", "-q", "-m", "more"]):
        subprocess.run(["git", *args], cwd=repo, check=True, env=env)


def _local_args(git_repo: Path, tmp_path: Path) -> list[str]:
    return [
        "--repo",
        str(git_repo),
        "--base",
        "main",
        "--head",
        "feature",
        "-o",
        str(tmp_path / "o.html"),
        "--no-open",
    ]


def test_main_excludes_test_and_generated_files(
    git_repo: Path, tmp_path, stub_pipeline
):
    """Test and generated files are filtered out of the diff that generate and
    render both see — generated ones judged from the repo at the head ref —
    and stderr says how many of each went."""
    _commit_files(
        git_repo,
        {
            "test_foo.py": "def test_foo(): ...\n",
            "uv.lock": "version = 1\n",
            "zz_generated.go": "// Code generated by x. DO NOT EDIT.\n\npackage x\n",
        },
    )
    result = runner.invoke(app, _local_args(git_repo, tmp_path))
    assert result.exit_code == 0, result.output
    diff = stub_pipeline["generate"]["diff"]
    assert diff.excluded_tests == ["test_foo.py"]
    assert diff.excluded_generated == ["uv.lock", "zz_generated.go"]
    assert "b/foo.py" in diff.diff_text
    assert "test_foo.py" not in diff.diff_text
    assert "uv.lock" not in diff.diff_text
    assert stub_pipeline["render"]["diff"] is diff
    assert "Excluding 1 test file and 2 generated files from the saga." in result.stderr


def test_main_with_nothing_to_exclude_prints_nothing(
    git_repo: Path, tmp_path, stub_pipeline
):
    """The fixture's foo.py/new.txt are neither test nor generated files: the
    diff passes through untouched and no exclusion line is printed."""
    result = runner.invoke(app, _local_args(git_repo, tmp_path))
    assert result.exit_code == 0, result.output
    diff = stub_pipeline["generate"]["diff"]
    assert diff.excluded_tests == []
    assert diff.excluded_generated == []
    assert "Excluding" not in result.stderr


def test_main_excludes_files_from_pr_diffs_too(tmp_path, stub_pipeline, monkeypatch):
    """PR mode reads the head's files from GitHub (stubbed here) to judge
    generated files, at the PR's head commit."""
    from saga.diff import DiffResult, PRDiff

    pr_text = (
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -1 +1 @@\n-a\n+b\n"
        "diff --git a/app.spec.ts b/app.spec.ts\n--- a/app.spec.ts\n"
        "+++ b/app.spec.ts\n@@ -1 +1 @@\n-a\n+b\n"
        "diff --git a/gen.go b/gen.go\n--- a/gen.go\n+++ b/gen.go\n"
        "@@ -1 +1 @@\n-a\n+b\n"
    )
    reads = []

    def fake_read_pr_files(url, rev, paths, limit=None):
        reads.append((url, rev, paths))
        return {"gen.go": b"// Code generated by x. DO NOT EDIT.\n\npackage x\n"}

    monkeypatch.setattr(cli, "read_pr_files", fake_read_pr_files)
    pr = PRDiff(
        diff=DiffResult(diff_text=pr_text, commits=[], diffstat=""),
        base="main",
        head="h",
        head_sha="f" * 40,
        url="https://github.com/o/r/pull/9",
    )
    monkeypatch.setattr(cli, "pr_diff", lambda target: pr)
    result = runner.invoke(
        app,
        [
            "https://github.com/o/r/pull/9",
            "-o",
            str(tmp_path / "o.html"),
            "--no-open",
        ],
    )
    assert result.exit_code == 0, result.output
    diff = stub_pipeline["generate"]["diff"]
    assert diff.excluded_tests == ["app.spec.ts"]
    assert diff.excluded_generated == ["gen.go"]
    assert diff.diff_text == pr_text[: pr_text.index("diff --git a/app.spec.ts")]
    # .gitattributes first, then the undecided files' contents — all at the
    # PR's head commit.
    assert reads == [
        ("https://github.com/o/r/pull/9", "f" * 40, [".gitattributes"]),
        ("https://github.com/o/r/pull/9", "f" * 40, ["app.py", "gen.go"]),
    ]


def test_main_pr_error_maps_to_exit_1(tmp_path, monkeypatch):
    def boom(target):
        raise SagaError("gh CLI not found")

    monkeypatch.setattr(cli, "pr_diff", boom)
    result = runner.invoke(
        app,
        ["https://github.com/o/r/pull/9", "-o", str(tmp_path / "o.html"), "--no-open"],
    )
    assert result.exit_code == 1
    assert "gh CLI not found" in result.output


def test_main_non_interactive_writes_and_exits_without_serving(
    git_repo: Path, tmp_path, stub_pipeline, monkeypatch
):
    """Piped/CI runs (no TTY) must not bind a port — they write and exit."""
    served = []
    monkeypatch.setattr(cli, "serve_saga", lambda *a, **k: served.append(a))
    monkeypatch.setattr(cli, "_interactive", lambda: False)
    result = runner.invoke(
        app, ["--repo", str(git_repo), "-o", str(tmp_path / "o.html"), "--no-open"]
    )
    assert result.exit_code == 0
    assert served == []


def test_main_interactive_auto_serves_the_output(
    git_repo: Path, tmp_path, stub_pipeline, monkeypatch
):
    """An interactive terminal auto-serves the freshly written file."""
    served = []
    monkeypatch.setattr(cli, "serve_saga", lambda f, **k: served.append((f, k)))
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    out = tmp_path / "o.html"
    result = runner.invoke(app, ["--repo", str(git_repo), "-o", str(out)])
    assert result.exit_code == 0
    assert served and Path(served[0][0]) == out
    assert served[0][1]["open_browser"] is True


def test_main_writes_each_run_into_a_new_private_temp_dir(
    git_repo: Path, tmp_path, stub_pipeline, monkeypatch
):
    """Without -o, every run writes into its own new temp directory, so runs
    started side by side each serve their own saga and none lands in the working
    directory. The directory is owner-only: the temp dir may be shared, and an
    autosave replaces the file with one created at the default umask."""
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.chdir(git_repo)
    served = []
    monkeypatch.setattr(cli, "serve_saga", lambda f, **k: served.append(Path(f)))
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    outputs = [runner.invoke(app, ["--repo", str(git_repo)]) for _ in range(2)]
    assert [r.exit_code for r in outputs] == [0, 0], [r.output for r in outputs]
    first, second = served
    assert first.parent != second.parent
    assert first.parent.parent == second.parent.parent == temp
    assert {stat.S_IMODE(p.parent.stat().st_mode) for p in served} == {0o700}
    assert first.read_text() == second.read_text() == "<html>saga</html>"
    assert f"Wrote {first} " in outputs[0].output
    assert f"Wrote {second} " in outputs[1].output
    assert not (git_repo / "saga.html").exists()


def test_main_passes_port_through_to_auto_serve(
    git_repo: Path, tmp_path, stub_pipeline, monkeypatch
):
    served = []
    monkeypatch.setattr(cli, "serve_saga", lambda f, **k: served.append((f, k)))
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    out = tmp_path / "o.html"
    result = runner.invoke(
        app, ["--repo", str(git_repo), "-o", str(out), "--port", "4200"]
    )
    assert result.exit_code == 0
    assert served[0][1]["port"] == 4200


def test_main_no_serve_skips_serving_even_interactively(
    git_repo: Path, tmp_path, stub_pipeline, monkeypatch
):
    served = []
    monkeypatch.setattr(cli, "serve_saga", lambda *a, **k: served.append(a))
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    opened = []
    monkeypatch.setattr(cli.webbrowser, "open", lambda uri: opened.append(uri))
    result = runner.invoke(
        app, ["--repo", str(git_repo), "-o", str(tmp_path / "o.html"), "--no-serve"]
    )
    assert result.exit_code == 0
    assert served == []
    # --no-serve still opens the static file by default.
    assert opened and opened[0].startswith("file://")


def test_main_model_flag_is_passed_through(git_repo: Path, tmp_path, stub_pipeline):
    runner.invoke(
        app,
        [
            "--repo",
            str(git_repo),
            "--model",
            "openai/gpt-4o",
            "-o",
            str(tmp_path / "o.html"),
            "--no-open",
        ],
    )
    assert stub_pipeline["generate"]["model"] == "openai/gpt-4o"


def test_main_retries_defaults_to_two(git_repo: Path, tmp_path, stub_pipeline):
    runner.invoke(
        app,
        ["--repo", str(git_repo), "-o", str(tmp_path / "o.html"), "--no-open"],
    )
    assert stub_pipeline["generate"]["retries"] == 2
    # A callback is wired so retries can be reported to the user.
    assert stub_pipeline["generate"]["on_retry"] is not None


def test_main_retries_flag_is_passed_through(git_repo: Path, tmp_path, stub_pipeline):
    runner.invoke(
        app,
        [
            "--repo",
            str(git_repo),
            "--retries",
            "0",
            "-o",
            str(tmp_path / "o.html"),
            "--no-open",
        ],
    )
    assert stub_pipeline["generate"]["retries"] == 0


def test_main_reports_a_retry_as_it_happens(git_repo: Path, tmp_path, monkeypatch):
    """A silent re-run looks like a hang; the callback is what makes it visible."""

    def retrying_generate(diff, *, base, head, commit_sha, on_retry, **kwargs):
        on_retry(SagaError("2 hunks unassigned"), 0, 2)
        return Saga(
            branch=head,
            base=base,
            commit_sha="abc",
            chapters=[Chapter(id="c1", title="t", summary="s", narration="n")],
        )

    monkeypatch.setattr(cli, "generate", retrying_generate)
    monkeypatch.setattr(cli, "render", lambda *a, **k: "<html>saga</html>")
    result = runner.invoke(
        app, ["--repo", str(git_repo), "-o", str(tmp_path / "o.html"), "--no-open"]
    )
    assert result.exit_code == 0
    assert "2 hunks unassigned — retrying (1/2)" in result.output


# --- subcommand dispatch --------------------------------------------------
#
# `saga` takes an optional positional target *and* dispatches subcommands, which
# click won't do on its own (the positional would swallow the subcommand name —
# see SagaGroup). So each subcommand is driven through the real app, not by
# calling its function.


def _saga_file(path: Path, saga_id: str = "deadbeef") -> Path:
    path.write_text(comments_block.render_block(comments_block.empty_envelope(saga_id)))
    return path


def test_serve_subcommand_serves_the_named_file(tmp_path, monkeypatch):
    served = []
    monkeypatch.setattr(cli, "serve_saga", lambda f, **k: served.append((f, k)))
    result = runner.invoke(app, ["serve", str(tmp_path / "saga.html")])
    assert result.exit_code == 0, result.output
    assert Path(served[0][0]) == tmp_path / "saga.html"
    assert served[0][1] == {"port": None, "open_browser": True}


def test_serve_subcommand_passes_port_and_no_open(tmp_path, monkeypatch):
    served = []
    monkeypatch.setattr(cli, "serve_saga", lambda f, **k: served.append((f, k)))
    result = runner.invoke(
        app, ["serve", str(tmp_path / "saga.html"), "--port", "50000", "--no-open"]
    )
    assert result.exit_code == 0, result.output
    assert served[0][1] == {"port": 50000, "open_browser": False}


def test_serve_subcommand_saga_error_maps_to_exit_1(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise SagaError("it is not a servable saga")

    monkeypatch.setattr(cli, "serve_saga", boom)
    result = runner.invoke(app, ["serve", str(tmp_path / "saga.html")])
    assert result.exit_code == 1
    assert "error: it is not a servable saga" in result.output


def test_comments_read_subcommand_prints_json(tmp_path):
    path = _saga_file(tmp_path / "saga.html")
    result = runner.invoke(app, ["comments", "read", str(path)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["inline"] == []


@pytest.mark.parametrize("sub", ["read", "push"])
def test_comments_subcommands_need_the_saga_file(sub):
    """No default file to fall back on: each saga run writes a file of its own."""
    result = runner.invoke(app, ["comments", sub])
    assert result.exit_code == 2
    assert "Missing argument 'FILE'" in result.output


def test_comments_read_missing_file_maps_to_exit_1(tmp_path):
    result = runner.invoke(app, ["comments", "read", str(tmp_path / "nope.html")])
    assert result.exit_code == 1
    assert "no saga file at" in result.output


def test_comments_push_outside_a_repo_errors(tmp_path):
    outside = tmp_path / "plain"
    outside.mkdir()
    result = runner.invoke(
        app,
        ["comments", "push", str(tmp_path / "saga.html"), "--repo", str(outside)],
    )
    assert result.exit_code == 1
    assert "not inside a git repository" in result.output


def test_comments_push_missing_file_maps_to_exit_1(git_repo: Path, tmp_path):
    result = runner.invoke(
        app,
        ["comments", "push", str(tmp_path / "nope.html"), "--repo", str(git_repo)],
    )
    assert result.exit_code == 1
    assert "no saga file at" in result.output
