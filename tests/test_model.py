"""Unit tests for the pure saga model: hunk parsing, diff reconstruction,
and the coverage invariant."""

import pytest

from saga.model import (
    Chapter,
    HunkRef,
    Saga,
    SagaError,
    parse_hunks,
    reconstruct_diff,
    slice_hunk,
    split_files,
    validate_coverage,
)

# A two-file diff: the first file has two hunks, the second is a new file.
TWO_FILE_DIFF = """\
diff --git a/foo.py b/foo.py
index 1111111..2222222 100644
--- a/foo.py
+++ b/foo.py
@@ -1,3 +1,3 @@
 a
-b
+B
 c
@@ -10,2 +10,3 @@
 x
+y
 z
diff --git a/new.txt b/new.txt
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/new.txt
@@ -0,0 +1,2 @@
+hello
+world
"""


def test_parse_hunks_ids_and_files():
    hunks = parse_hunks(TWO_FILE_DIFF)
    assert [h.id for h in hunks] == ["h0", "h1", "h2"]
    assert [h.file_path for h in hunks] == ["foo.py", "foo.py", "new.txt"]
    # Each foo.py hunk shares the same preamble; new.txt has its own.
    assert hunks[0].preamble == hunks[1].preamble
    assert hunks[2].preamble != hunks[0].preamble
    assert hunks[0].body.startswith("@@ -1,3 +1,3 @@")
    assert hunks[2].body.startswith("@@ -0,0 +1,2 @@")


def test_new_file_path_uses_new_side():
    """A new file's path must come from ``+++ b/…``, not the ``/dev/null`` old side."""
    hunks = parse_hunks(TWO_FILE_DIFF)
    assert hunks[2].file_path == "new.txt"


def test_files_without_hunks_are_skipped():
    rename_only = (
        "diff --git a/old.py b/new.py\n"
        "similarity index 100%\n"
        "rename from old.py\n"
        "rename to new.py\n"
    )
    assert parse_hunks(rename_only) == []


def test_hunkless_file_block_does_not_truncate_later_files():
    """A hunk-less block (here a pure rename) between two changed files must be
    skipped without dropping the files after it — every later hunk still has to
    reach ``validate_coverage``, or the coverage invariant passes on a partial
    parse."""
    diff = (
        "diff --git a/foo.py b/foo.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/foo.py\n"
        "+++ b/foo.py\n"
        "@@ -1,3 +1,3 @@\n"
        " a\n"
        "-b\n"
        "+B\n"
        " c\n"
        "diff --git a/old.py b/renamed.py\n"
        "similarity index 100%\n"
        "rename from old.py\n"
        "rename to renamed.py\n"
        "diff --git a/bar.py b/bar.py\n"
        "index 4444444..5555555 100644\n"
        "--- a/bar.py\n"
        "+++ b/bar.py\n"
        "@@ -1,2 +1,3 @@\n"
        " p\n"
        "+q\n"
        " r\n"
    )
    hunks = parse_hunks(diff)
    assert [(h.id, h.file_path) for h in hunks] == [("h0", "foo.py"), ("h1", "bar.py")]
    # Each body stops at its own file block — the rename's lines belong to
    # neither hunk.
    assert hunks[0].body == "@@ -1,3 +1,3 @@\n a\n-b\n+B\n c\n"
    assert hunks[1].body == "@@ -1,2 +1,3 @@\n p\n+q\n r\n"


def test_split_files_pairs_each_block_with_its_displayed_path():
    """One block per ``diff --git`` header — hunk-less ones included — and the
    blocks rejoin into the original diff, so any subset is a valid diff."""
    rename = (
        "diff --git a/old.py b/renamed.py\n"
        "similarity index 100%\n"
        "rename from old.py\n"
        "rename to renamed.py\n"
    )
    deletion = (
        "diff --git a/gone_test.go b/gone_test.go\n"
        "deleted file mode 100644\n"
        "index 1111111..0000000\n"
        "--- a/gone_test.go\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-package gone\n"
    )
    diff = TWO_FILE_DIFF + rename + deletion
    files = split_files(diff)
    # A rename is named by its new side; a deletion (``+++ /dev/null``) by the
    # path in its ``diff --git`` line.
    assert [path for path, _ in files] == [
        "foo.py",
        "new.txt",
        "renamed.py",
        "gone_test.go",
    ]
    assert files[2][1] == rename
    assert files[3][1] == deletion
    assert "".join(block for _, block in files) == diff


# Headers exactly as git (default core.quotePath) writes them for paths with
# non-ASCII bytes, quotes, backslashes, and tabs — including the trailing tab git
# appends to a ``+++`` path that contains a space.
QUOTED_PATHS_DIFF = "".join(
    line + "\n"
    for line in [
        r'diff --git "a/caf\303\251/test_api.py" "b/caf\303\251/test_api.py"',
        "new file mode 100644",
        "--- /dev/null",
        r'+++ "b/caf\303\251/test_api.py"',
        "@@ -0,0 +1 @@",
        "+a",
        r'diff --git "a/g\303\262ne_test.go" "b/g\303\262ne_test.go"',
        "deleted file mode 100644",
        r'--- "a/g\303\262ne_test.go"',
        "+++ /dev/null",
        "@@ -1 +0,0 @@",
        "-x",
        r'diff --git a/old_test.go "b/n\303\253w_test.go"',
        "similarity index 100%",
        "rename from old_test.go",
        r'rename to "n\303\253w_test.go"',
        r'diff --git "a/say \"hi\"\\x_test.go" "b/say \"hi\"\\x_test.go"',
        "new file mode 100644",
        "--- /dev/null",
        r'+++ "b/say \"hi\"\\x_test.go"' + "\t",
        "@@ -0,0 +1 @@",
        "+a",
        r'diff --git "a/tab\there_test.go" "b/tab\there_test.go"',
        "new file mode 100644",
        "--- /dev/null",
        r'+++ "b/tab\there_test.go"',
        "@@ -0,0 +1 @@",
        "+b",
    ]
)


def test_split_files_decodes_git_quoted_paths():
    """Quoted paths come back as the real file names — from the ``+++`` line,
    and from the ``diff --git`` header for a deletion and a hunk-less rename."""
    assert [path for path, _ in split_files(QUOTED_PATHS_DIFF)] == [
        "café/test_api.py",
        "gòne_test.go",
        "nëw_test.go",
        'say "hi"\\x_test.go',
        "tab\there_test.go",
    ]
    # The same decoded path labels each hunk in the prompt.
    assert parse_hunks(QUOTED_PATHS_DIFF)[0].file_path == "café/test_api.py"


def test_split_files_of_empty_diff_is_empty():
    assert split_files("") == []


def test_hunks_within_one_file_do_not_bleed_into_each_other():
    """With three hunks in one file, each body must end at the *next* ``@@``."""
    diff = (
        "diff --git a/multi.py b/multi.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/multi.py\n"
        "+++ b/multi.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-one\n"
        "+ONE\n"
        " two\n"
        "@@ -10,2 +10,2 @@\n"
        "-ten\n"
        "+TEN\n"
        " eleven\n"
        "@@ -20,2 +20,2 @@\n"
        "-twenty\n"
        "+TWENTY\n"
        " lastline\n"
    )
    hunks = parse_hunks(diff)
    assert [h.id for h in hunks] == ["h0", "h1", "h2"]
    assert hunks[0].body == "@@ -1,2 +1,2 @@\n-one\n+ONE\n two\n"
    assert hunks[1].body == "@@ -10,2 +10,2 @@\n-ten\n+TEN\n eleven\n"
    assert hunks[2].body == "@@ -20,2 +20,2 @@\n-twenty\n+TWENTY\n lastline\n"
    assert reconstruct_diff(hunks) == diff


def test_reconstruct_full_diff_roundtrips():
    hunks = parse_hunks(TWO_FILE_DIFF)
    assert reconstruct_diff(hunks) == TWO_FILE_DIFF


def test_reconstruct_subset_groups_by_file():
    hunks = parse_hunks(TWO_FILE_DIFF)
    # A chapter interleaving the new file and the second foo.py hunk.
    chapter = reconstruct_diff([hunks[2], hunks[1]])
    # Both files' preambles appear exactly once, in first-seen order.
    assert chapter.count("diff --git a/new.txt") == 1
    assert chapter.count("diff --git a/foo.py") == 1
    assert chapter.index("new.txt") < chapter.index("foo.py")
    assert "@@ -1,3 +1,3 @@" not in chapter  # h0 excluded
    assert "@@ -10,2 +10,3 @@" in chapter  # h1 included


# One hunk with two separate edits: ``b``→``B`` near the top, ``e``/``f``
# inserted lower down, with context between — the shape git produces when two
# nearby functions change.
TWO_EDIT_HUNK = """\
diff --git a/two.py b/two.py
--- a/two.py
+++ b/two.py
@@ -10,6 +10,8 @@ def outer():
 a
-b
+B
 c
 d
+e
+f
 g
 h
"""


def test_hunk_lines_are_the_body_after_the_header():
    (hunk,) = parse_hunks(TWO_EDIT_HUNK)
    assert hunk.lines == [" a", "-b", "+B", " c", " d", "+e", "+f", " g", " h"]


def test_hunk_ref_parses_whole_ranged_and_single_line_forms():
    assert HunkRef.parse("h3") == HunkRef("h3")
    assert HunkRef.parse("h3:6-23") == HunkRef("h3", 6, 23)
    # A model naming one line writes ``h3:6``, not ``h3:6-6``; accept it.
    assert HunkRef.parse("h3:6") == HunkRef("h3", 6, 6)


@pytest.mark.parametrize("ref", ["3", "h3:", "h3:6-", "h3:a-b", "h3 : 6-23", "H3"])
def test_hunk_ref_rejects_malformed(ref):
    with pytest.raises(SagaError, match="Malformed hunk reference"):
        HunkRef.parse(ref)


def test_slice_hunk_recomputes_header_and_pads_with_context_only():
    (hunk,) = parse_hunks(TWO_EDIT_HUNK)
    # Lines 6-7 (``+e``, ``+f``). Backward padding stops at ``+B`` (a change
    # belonging to the other edit) after two context lines; forward takes two.
    lower = slice_hunk(hunk, 6, 7)
    assert lower.id == "h0:6-7"
    assert lower.file_path == hunk.file_path
    assert lower.preamble == hunk.preamble
    assert lower.body == "@@ -12,4 +12,6 @@\n c\n d\n+e\n+f\n g\n h\n"
    # Lines 2-3 (``-b``/``+B``): one context line above, two below.
    upper = slice_hunk(hunk, 2, 3)
    assert upper.body == "@@ -10,4 +10,4 @@\n a\n-b\n+B\n c\n d\n"


def test_slice_hunk_of_pure_addition_has_no_padding_and_zero_old_side():
    new_file = parse_hunks(TWO_FILE_DIFF)[2]  # @@ -0,0 +1,2 @@
    assert slice_hunk(new_file, 2, 2).body == "@@ -0,0 +2,1 @@\n+world\n"


def test_slice_hunk_skips_no_newline_marker_when_counting():
    diff = (
        "diff --git a/t.txt b/t.txt\n--- a/t.txt\n+++ b/t.txt\n"
        "@@ -1,2 +1,2 @@\n-x\n+X\n\\ No newline at end of file\n-y\n+Y\n"
    )
    (hunk,) = parse_hunks(diff)
    # The marker (ordinal 3) sits on neither side, so ``-y`` is still old line 2.
    assert slice_hunk(hunk, 4, 5).body == "@@ -2,1 +2,1 @@\n-y\n+Y\n"


@pytest.mark.parametrize(
    ("start", "end", "msg"),
    [
        (0, 2, "out of range"),
        (8, 10, "out of range"),
        (3, 2, "out of range"),
        (4, 5, "no changed lines"),
    ],
)
def test_slice_hunk_rejects_bad_ranges(start, end, msg):
    (hunk,) = parse_hunks(TWO_EDIT_HUNK)
    with pytest.raises(SagaError, match=msg):
        slice_hunk(hunk, start, end)


def test_hunk_ref_resolve_returns_whole_hunk_or_slice():
    (hunk,) = parse_hunks(TWO_EDIT_HUNK)
    assert HunkRef.parse("h0").resolve(hunk) is hunk
    assert HunkRef.parse("h0:6-7").resolve(hunk) == slice_hunk(hunk, 6, 7)


def test_reconstruct_slices_of_one_hunk_share_the_preamble():
    (hunk,) = parse_hunks(TWO_EDIT_HUNK)
    out = reconstruct_diff([slice_hunk(hunk, 2, 3), slice_hunk(hunk, 6, 7)])
    assert out.count("diff --git a/two.py") == 1
    assert out.count("\n@@ ") == 2


def _chapter(cid, hunks):
    return Chapter(id=cid, title="t", summary="s", narration="n", hunks=hunks)


def test_validate_coverage_accepts_ranges_that_tile_a_hunk():
    hunks = parse_hunks(TWO_EDIT_HUNK)
    chapters = [_chapter("ch1", ["h0:2-3"]), _chapter("ch2", ["h0:6-7"])]
    validate_coverage(chapters, hunks)  # no raise


def test_validate_coverage_reports_gaps_as_pasteable_references():
    hunks = parse_hunks(TWO_FILE_DIFF + TWO_EDIT_HUNK)  # h0 h1 h2 h3
    chapters = [_chapter("ch1", ["h0", "h1", "h2:1", "h3:2-3"])]
    with pytest.raises(SagaError, match=r"h2:2, h3:6-7\."):
        validate_coverage(chapters, hunks)


# A hunk whose two functions are separated by an added blank line — the seam a
# model splitting at function boundaries leaves uncovered.
BLANK_SEAM_HUNK = """\
diff --git a/seam.py b/seam.py
--- /dev/null
+++ b/seam.py
@@ -0,0 +1,5 @@
+def one():
+    pass
+
+def two():
+    pass
"""


def test_validate_coverage_does_not_require_blank_changed_lines():
    hunks = parse_hunks(BLANK_SEAM_HUNK)
    chapters = [_chapter("ch1", ["h0:1-2"]), _chapter("ch2", ["h0:4-5"])]
    validate_coverage(chapters, hunks)  # line 3 (``+``) needs no chapter


def test_validate_coverage_still_requires_every_hunk_to_be_referenced():
    """A hunk of only blank-line changes has no line that needs covering, but it
    must still appear somewhere — the saga shows the whole diff."""
    blank_only = (
        "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1,2 +1,3 @@\n a\n+\n b\n"
    )
    hunks = parse_hunks(TWO_FILE_DIFF + blank_only)  # h3 is the blank-only hunk
    with pytest.raises(SagaError, match=r"chapter: h3\."):
        validate_coverage([_chapter("ch1", ["h0", "h1", "h2"])], hunks)
    validate_coverage([_chapter("ch1", ["h0", "h1", "h2", "h3"])], hunks)


def test_validate_coverage_rejects_invalid_range():
    hunks = parse_hunks(TWO_FILE_DIFF)
    chapters = [_chapter("ch1", ["h0", "h1", "h2:1-5"])]
    with pytest.raises(SagaError, match="h2:1-5 is out of range"):
        validate_coverage(chapters, hunks)


def test_validate_coverage_rejects_malformed_reference():
    hunks = parse_hunks(TWO_FILE_DIFF)
    chapters = [_chapter("ch1", ["h0", "h1", "h2:1-"])]
    with pytest.raises(SagaError, match="Malformed hunk reference"):
        validate_coverage(chapters, hunks)


def test_validate_coverage_accepts_full_coverage():
    hunks = parse_hunks(TWO_FILE_DIFF)
    chapters = [_chapter("ch1", ["h0", "h1"]), _chapter("ch2", ["h2"])]
    validate_coverage(chapters, hunks)  # no raise


def test_validate_coverage_allows_overlap():
    hunks = parse_hunks(TWO_FILE_DIFF)
    chapters = [_chapter("ch1", ["h0", "h1", "h2"]), _chapter("ch2", ["h1"])]
    validate_coverage(chapters, hunks)  # overlap is fine; coverage is the rule


def test_validate_coverage_rejects_unassigned_hunk():
    hunks = parse_hunks(TWO_FILE_DIFF)
    chapters = [_chapter("ch1", ["h0", "h1"])]  # h2 missing
    with pytest.raises(SagaError, match="h2"):
        validate_coverage(chapters, hunks)


def test_validate_coverage_rejects_unknown_hunk():
    hunks = parse_hunks(TWO_FILE_DIFF)
    chapters = [_chapter("ch1", ["h0", "h1", "h2", "h9"])]
    with pytest.raises(SagaError, match="h9"):
        validate_coverage(chapters, hunks)


def test_validate_coverage_rejects_empty():
    hunks = parse_hunks(TWO_FILE_DIFF)
    with pytest.raises(SagaError, match="no chapters"):
        validate_coverage([], hunks)


def test_deleted_file_path_falls_back_to_diff_git_header():
    """A pure deletion has ``+++ /dev/null``; the path must come from the
    ``diff --git a/… b/…`` header instead."""
    delete_diff = (
        "diff --git a/gone.py b/gone.py\n"
        "deleted file mode 100644\n"
        "index 1111111..0000000\n"
        "--- a/gone.py\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n"
        "-a\n"
        "-b\n"
    )
    hunks = parse_hunks(delete_diff)
    assert [h.file_path for h in hunks] == ["gone.py"]


def test_noprefix_diff_path_comes_from_the_plus_line():
    """With ``diff.noprefix`` set in the user's git config, git emits no
    ``a/``/``b/`` prefixes, so the ``diff --git`` fallback regex cannot match at
    all. The ``+++`` line is then the only usable source of the path."""
    noprefix = (
        "diff --git foo.py foo.py\n"
        "index 1111111..2222222 100644\n"
        "--- foo.py\n"
        "+++ foo.py\n"
        "@@ -1,2 +1,2 @@\n"
        " a\n"
        "-b\n"
        "+B\n"
    )
    hunks = parse_hunks(noprefix)
    assert [h.file_path for h in hunks] == ["foo.py"]


def test_path_containing_b_slash_is_not_truncated():
    """A path with ``" b/"`` inside it makes the greedy fallback regex backtrack to
    the *last* ``" b/"`` and yield only ``name.txt``. The ``+++`` line carries the
    whole path. (git appends a tab after paths containing spaces; it is stripped.)"""
    spacey = (
        "diff --git a/spacey b/name.txt b/spacey b/name.txt\n"
        "index 1111111..2222222 100644\n"
        "--- a/spacey b/name.txt\t\n"
        "+++ b/spacey b/name.txt\t\n"
        "@@ -1 +1 @@\n"
        "-p\n"
        "+q\n"
    )
    hunks = parse_hunks(spacey)
    assert [h.file_path for h in hunks] == ["spacey b/name.txt"]


def test_noprefix_deleted_file_has_no_recoverable_path():
    """The one case where both sources fail: ``diff.noprefix`` *and* a deletion.
    The ``+++`` side is ``/dev/null`` and the fallback regex needs the ``a/`` prefix
    that isn't there, so the path comes back empty. This characterizes the gap
    rather than blessing it — closing it needs a prefix-agnostic fallback."""
    noprefix_delete = (
        "diff --git gone.py gone.py\n"
        "deleted file mode 100644\n"
        "index 1111111..0000000\n"
        "--- gone.py\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n"
        "-a\n"
        "-b\n"
    )
    hunks = parse_hunks(noprefix_delete)
    assert [h.file_path for h in hunks] == [""]


def test_chapter_dict_roundtrip():
    ch = Chapter(
        id="c1",
        title="T",
        summary="S",
        narration="N",
        hunks=["h0", "h1"],
        plan_step="step 2",
        confidence="high",
        deviation="drifted",
        qa="Visually check the panel on mobile.",
    )
    assert Chapter.from_dict(ch.to_dict()) == ch


def test_chapter_from_dict_defaults_and_normalizes_confidence():
    ch = Chapter.from_dict({"id": "c1", "confidence": "bogus"})
    assert ch.title == "" and ch.hunks == []
    assert ch.confidence == "medium"  # unknown level normalized
    assert ch.deviation is None


def test_saga_dict_roundtrip():
    saga = Saga(
        branch="feature",
        base="main",
        commit_sha="abc123",
        generated_at="2026-07-11T00:00:00Z",
        title="Add the thing",
        summary="A one-line summary of the change.",
        chapters=[
            Chapter(id="c1", title="t", summary="s", narration="n", hunks=["h0"])
        ],
    )
    restored = Saga.from_dict(saga.to_dict())
    assert restored.to_dict() == saga.to_dict()


def test_verdict_counts():
    saga = Saga(
        branch="b",
        base="main",
        commit_sha="abc",
        chapters=[
            Chapter(id="c1", title="", summary="", narration="", confidence="low"),
            Chapter(id="c2", title="", summary="", narration="", deviation="changed X"),
            Chapter(id="c3", title="", summary="", narration="", confidence="high"),
        ],
    )
    v = saga.verdict()
    assert v == {"chapters": 3, "deviations": 1, "low_confidence": 1}
