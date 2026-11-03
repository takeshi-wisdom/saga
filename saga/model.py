"""Data model for PR sagas — the chapter-based review of one change set.

A saga partitions a change set's whole diff into ordered *chapters* that
tell a coherent story. This module is the pure, side-effect-light core:

* ``parse_hunks`` splits a unified diff into individually addressable ``Hunk``s
  (stable ``h0, h1, …`` ids in diff order), and ``reconstruct_diff`` rebuilds a
  valid unified-diff string for any subset of them — so the browser can render a
  single chapter through diff2html with the *same* file/line anchors the full
  diff uses.
* ``HunkRef`` is how a chapter points at a hunk: the whole hunk (``h3``) or a
  range of its lines (``h3:6-23``). ``slice_hunk`` cuts that range out as a
  valid hunk of its own, so one git hunk can be split across chapters.
* ``Chapter``/``Saga`` are the persisted shape (``to_dict``/``from_dict``).
* ``validate_coverage`` enforces the hard invariant: every changed line belongs
  to at least one chapter. It raises ``SagaError`` loudly on any gap.

Stdlib only — this is the standalone core and has no external dependencies.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

CONFIDENCE_LEVELS = ("high", "medium", "low")


class SagaError(Exception):
    """Raised when a saga is malformed or fails the coverage invariant.

    Carries a human-readable message surfaced to the reviewer as a non-blocking
    notice before falling back to the standard diff.
    """


# ---------------------------------------------------------------------------
# Hunk parsing / diff reconstruction
# ---------------------------------------------------------------------------

_DIFF_GIT_RE = re.compile(r"^diff --git ", re.MULTILINE)


@dataclass(frozen=True)
class Hunk:
    """One ``@@`` hunk of a unified diff, addressable by a stable id.

    ``preamble`` is the file-level header (``diff --git`` … through the ``+++``
    line) shared by every hunk of that file; ``body`` is the ``@@`` line plus its
    context/change lines. Reconstructing a file emits the preamble once followed
    by each of its hunks' bodies — a valid unified diff diff2html can render.
    """

    id: str
    file_path: str
    preamble: str
    body: str

    @property
    def lines(self) -> list[str]:
        """The hunk's lines after the ``@@`` header, split on ``\\n`` exactly as
        ``parse_hunks`` split the diff.

        Ordinal ``n`` (1-based) into this list is the line a ``HunkRef`` range
        addresses — and the number the prompt prints beside that line, so the
        model and the slicer agree on what ``h3:6-23`` means.
        """
        lines = self.body.split("\n")
        if lines and lines[-1] == "":
            lines.pop()  # the body's trailing newline
        return lines[1:]


# The new side of a ``diff --git`` header, quoted or not: the last ``b/…`` or
# ``"b/…"`` token on the line.
_DIFF_GIT_NEW_SIDE_RE = re.compile(r'^diff --git "?a/.* ("?b/.*)$', re.MULTILINE)


def _unquote_path(token: str) -> str:
    """A path token from a diff header with git's C-style quoting undone.

    Git wraps a path holding special characters — ``"``, ``\\``, control
    characters, and (by default, ``core.quotePath``) any non-ASCII byte — in
    double quotes, writing those characters as C escapes and octal bytes:
    ``"b/caf\\303\\251.py"`` is ``b/café.py``. An unquoted token is returned as is.
    """
    if len(token) < 2 or token[0] != '"' or token[-1] != '"':
        return token
    # unicode_escape reads octal escapes as Latin-1 code points, one per byte;
    # round-trip through Latin-1 to get those bytes back and decode them as UTF-8.
    raw = token[1:-1].encode("utf-8").decode("unicode_escape")
    return raw.encode("latin-1").decode("utf-8", errors="replace")


def _strip_new_side(token: str) -> str:
    path = _unquote_path(token.strip())
    return path[2:] if path.startswith("b/") else path


def _file_path_from_preamble(preamble: str) -> str:
    """The new-side path diff2html shows in its file header (``+++ b/<path>``).

    Falls back to the ``diff --git`` header's ``b/<path>`` side for deletions
    (``+++ /dev/null``) and changes with no ``+++`` line (pure renames,
    mode-only, binary). Either way a quoted path is decoded (see
    ``_unquote_path``).
    """
    for line in preamble.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target and target != "/dev/null":
                return _strip_new_side(target)
    m = _DIFF_GIT_NEW_SIDE_RE.search(preamble)
    return _strip_new_side(m.group(1)) if m else ""


def split_files(diff_text: str) -> list[tuple[str, str]]:
    """Split a unified diff into one ``(path, block)`` per file, in diff order.

    Each block runs from its ``diff --git`` line up to the next one, so joining
    any subset of blocks is again a valid unified diff. *path* is the new-side
    path diff2html shows (see ``_file_path_from_preamble``), read from the
    block's header only — never from its hunk lines.
    """
    starts = [m.start() for m in _DIFF_GIT_RE.finditer(diff_text)]
    files: list[tuple[str, str]] = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(diff_text)
        block = diff_text[start:end]
        at_idx = block.find("\n@@")
        header = block if at_idx == -1 else block[: at_idx + 1]
        files.append((_file_path_from_preamble(header), block))
    return files


def parse_hunks(diff_text: str) -> list[Hunk]:
    """Split a unified diff into ``Hunk``s with stable ``h0, h1, …`` ids.

    Files with no ``@@`` hunk (pure renames, mode-only changes) contribute no
    hunks — there is nothing line-addressable to review.
    """
    hunks: list[Hunk] = []
    for file_path, block in split_files(diff_text):
        at_idx = block.find("\n@@")
        if at_idx == -1:
            continue  # no hunks in this file block
        preamble = block[: at_idx + 1]  # keep the trailing newline
        rest = block[at_idx + 1 :]
        # Each hunk runs from an "@@" line to the next "@@" (or end of block).
        for m in re.finditer(r"(?m)^@@ ", rest):
            h_start = m.start()
            nxt = rest.find("\n@@ ", h_start + 1)
            h_end = nxt + 1 if nxt != -1 else len(rest)
            hunks.append(
                Hunk(
                    id=f"h{len(hunks)}",
                    file_path=file_path,
                    preamble=preamble,
                    body=rest[h_start:h_end],
                )
            )
    return hunks


def reconstruct_diff(hunks: list[Hunk]) -> str:
    """Rebuild a valid unified diff from an ordered subset of hunks.

    Hunks are grouped by file (first-seen order preserved); each file's preamble
    is emitted once, then its selected hunk bodies in the given order. The result
    renders through diff2html exactly like the full view.
    """
    out: list[str] = []
    seen_preamble: set[str] = set()
    for hunk in hunks:
        if hunk.preamble not in seen_preamble:
            out.append(hunk.preamble)
            seen_preamble.add(hunk.preamble)
        out.append(hunk.body)
    return "".join(out)


# ---------------------------------------------------------------------------
# Hunk references / slicing
# ---------------------------------------------------------------------------

_HUNK_REF_RE = re.compile(r"^(h\d+)(?::(\d+)(?:-(\d+))?)?$")
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
# Context lines a slice borrows from its parent on each side, mirroring git's
# default ``-U3`` so a slice reads like any other hunk.
_SLICE_CONTEXT = 3


def _is_change(line: str) -> bool:
    return line.startswith(("+", "-"))


def _needs_coverage(line: str) -> bool:
    """A changed line with content. A blank line added or removed between two
    functions is nothing to review, and it is exactly what a model splitting a
    hunk at function boundaries leaves out — so it must not fail coverage."""
    return _is_change(line) and bool(line[1:].strip())


def _on_old_side(line: str) -> bool:
    return line.startswith((" ", "-"))


def _on_new_side(line: str) -> bool:
    return line.startswith((" ", "+"))


def slice_hunk(hunk: Hunk, start: int, end: int) -> Hunk:
    """Cut lines ``start``..``end`` (1-based ordinals into ``hunk.lines``,
    inclusive) out of *hunk* as a valid hunk of its own.

    The slice borrows up to ``_SLICE_CONTEXT`` *context* lines from the parent
    on each side — never a neighbouring change, which would belong to another
    chapter — and gets a recomputed ``@@`` header so diff2html numbers its lines
    exactly as the full diff does. The id is the reference that names it
    (``h3:6-23``).

    Raises ``SagaError`` when the range is out of bounds, reversed, or contains
    no changed line (a slice of pure context has nothing to review).
    """
    lines = hunk.lines
    n = len(lines)
    ref = f"{hunk.id}:{start}-{end}"
    if not 1 <= start <= end <= n:
        raise SagaError(f"{ref} is out of range: {hunk.id} has lines 1-{n}.")
    if not any(_is_change(line) for line in lines[start - 1 : end]):
        raise SagaError(f"{ref} contains no changed lines.")

    lo, hi = start - 1, end  # half-open slice of ``lines``
    for _ in range(_SLICE_CONTEXT):
        if lo > 0 and lines[lo - 1].startswith(" "):
            lo -= 1
    for _ in range(_SLICE_CONTEXT):
        if hi < n and lines[hi].startswith(" "):
            hi += 1

    m = _HUNK_HEADER_RE.match(hunk.body)
    if m is None:
        raise SagaError(f"{hunk.id} has a malformed hunk header.")
    old_start, new_start = int(m.group(1)), int(m.group(2))
    for line in lines[:lo]:
        old_start += _on_old_side(line)
        new_start += _on_new_side(line)
    chunk = lines[lo:hi]
    old_count = sum(_on_old_side(line) for line in chunk)
    new_count = sum(_on_new_side(line) for line in chunk)
    # git's convention for an empty side: the number names the line *before*
    # the (absent) range, and ``0`` when the file side is empty.
    if old_count == 0:
        old_start = max(old_start - 1, 0)
    if new_count == 0:
        new_start = max(new_start - 1, 0)
    header = f"@@ -{old_start},{old_count} +{new_start},{new_count} @@"
    return Hunk(
        id=ref,
        file_path=hunk.file_path,
        preamble=hunk.preamble,
        body="\n".join([header, *chunk]) + "\n",
    )


@dataclass(frozen=True)
class HunkRef:
    """A chapter's pointer at a hunk: ``h3`` for the whole hunk, ``h3:6-23`` for
    lines 6..23 (1-based ordinals into ``Hunk.lines``, inclusive), ``h3:6`` for
    the single line 6.

    ``start``/``end`` are ``None`` for a whole-hunk reference. ``Chapter.hunks``
    stores these as the strings the model emitted; ``parse`` is the one place
    that grammar is read.
    """

    hunk_id: str
    start: int | None = None
    end: int | None = None

    @classmethod
    def parse(cls, ref: str) -> HunkRef:
        m = _HUNK_REF_RE.match(ref)
        if m is None:
            raise SagaError(
                f"Malformed hunk reference {ref!r}: use 'h3' for a whole hunk, "
                "'h3:6-23' for a line range, or 'h3:6' for one line."
            )
        hunk_id, start, end = m.groups()
        if start is None:
            return cls(hunk_id)
        return cls(hunk_id, int(start), int(end if end is not None else start))

    def resolve(self, hunk: Hunk) -> Hunk:
        """The hunk this reference selects: *hunk* itself, or the slice of it.

        Raises ``SagaError`` on an invalid range (see ``slice_hunk``).
        """
        if self.start is None or self.end is None:
            return hunk
        return slice_hunk(hunk, self.start, self.end)


# ---------------------------------------------------------------------------
# Chapter / Saga model
# ---------------------------------------------------------------------------


@dataclass
class Chapter:
    """One ordered chapter of a saga.

    ``hunks`` lists the hunk references this chapter covers — ``h3`` for a whole
    hunk or ``h3:6-23`` for a line range of it (see ``HunkRef``). ``deviation``
    is set (to the agent's explanation) only when the implementation diverged
    from the stated intent; ``qa`` carries an optional manual-QA recommendation (a short
    sentence), set only when the chapter's changes are not well-covered by
    automated tests. Both are ``None`` when nothing is worth flagging.
    """

    id: str
    title: str
    summary: str
    narration: str
    hunks: list[str] = field(default_factory=list)
    plan_step: str | None = None
    confidence: str = "medium"
    deviation: str | None = None
    qa: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> Chapter:
        confidence = d.get("confidence", "medium")
        if confidence not in CONFIDENCE_LEVELS:
            confidence = "medium"
        return cls(
            id=d["id"],
            title=d.get("title", ""),
            summary=d.get("summary", ""),
            narration=d.get("narration", ""),
            hunks=list(d.get("hunks", [])),
            plan_step=d.get("plan_step"),
            confidence=confidence,
            deviation=d.get("deviation") or None,
            qa=d.get("qa"),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "narration": self.narration,
            "hunks": self.hunks,
            "plan_step": self.plan_step,
            "confidence": self.confidence,
            "deviation": self.deviation,
            "qa": self.qa,
        }


@dataclass
class Saga:
    """A change set's saga: ordered chapters + diff context."""

    branch: str
    base: str
    commit_sha: str
    generated_at: str = ""
    title: str = ""
    summary: str = ""
    chapters: list[Chapter] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict) -> Saga:
        return cls(
            branch=d.get("branch", ""),
            base=d.get("base", ""),
            commit_sha=d.get("commit_sha", ""),
            generated_at=d.get("generated_at", ""),
            title=d.get("title", ""),
            summary=d.get("summary", ""),
            chapters=[Chapter.from_dict(c) for c in d.get("chapters", [])],
        )

    def to_dict(self) -> dict:
        return {
            "branch": self.branch,
            "base": self.base,
            "commit_sha": self.commit_sha,
            "generated_at": self.generated_at,
            "title": self.title,
            "summary": self.summary,
            "chapters": [c.to_dict() for c in self.chapters],
        }

    def verdict(self) -> dict:
        """The top-line summary rendered above the table of contents.

        Computed here (not trusted from the LLM) so the counts always match the
        chapters actually present.
        """
        return {
            "chapters": len(self.chapters),
            "deviations": sum(1 for c in self.chapters if c.deviation),
            "low_confidence": sum(1 for c in self.chapters if c.confidence == "low"),
        }


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _ranges(ordinals: list[int]) -> list[tuple[int, int]]:
    """Collapse sorted ordinals into inclusive ``(start, end)`` runs."""
    runs: list[tuple[int, int]] = []
    for n in ordinals:
        if runs and runs[-1][1] == n - 1:
            runs[-1] = (runs[-1][0], n)
        else:
            runs.append((n, n))
    return runs


def validate_coverage(chapters: list[Chapter], hunks: list[Hunk]) -> None:
    """Enforce the hard invariant: every hunk is referenced by some chapter, and
    every changed line with content belongs to at least one chapter.

    Each chapter reference is parsed as a ``HunkRef`` and resolved against its
    hunk, so a malformed reference, an unknown hunk id, or an invalid line range
    raises ``SagaError`` before coverage is judged. Context lines and blank
    changed lines never need covering (see ``_needs_coverage``). Gaps are
    reported as references the model can paste back (``h2``, ``h3:24-41``).
    Chapters overlapping (a line in two chapters) is allowed — coverage, not
    partition, is the contract.
    """
    if not chapters:
        raise SagaError("Saga has no chapters.")

    by_id = {h.id: h for h in hunks}
    covered: dict[str, set[int]] = {h.id: set() for h in hunks}
    unknown: set[str] = set()
    for ch in chapters:
        for raw in ch.hunks:
            ref = HunkRef.parse(raw)
            hunk = by_id.get(ref.hunk_id)
            if hunk is None:
                unknown.add(ref.hunk_id)
                continue
            ref.resolve(hunk)  # validates the range
            start, end = (
                (1, len(hunk.lines))
                if ref.start is None or ref.end is None
                else (ref.start, ref.end)
            )
            covered[hunk.id].update(range(start, end + 1))

    if unknown:
        raise SagaError(
            f"Chapters reference unknown hunks: {', '.join(sorted(unknown))}."
        )

    gaps: list[str] = []
    for hunk in hunks:
        if not covered[hunk.id]:
            gaps.append(hunk.id)
            continue
        missing = [
            i
            for i, line in enumerate(hunk.lines, 1)
            if _needs_coverage(line) and i not in covered[hunk.id]
        ]
        gaps.extend(
            f"{hunk.id}:{a}-{b}" if a != b else f"{hunk.id}:{a}"
            for a, b in _ranges(missing)
        )
    if gaps:
        raise SagaError(
            f"Changed lines not assigned to any chapter: {', '.join(gaps)}."
        )
