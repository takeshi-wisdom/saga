#!/usr/bin/env python3
"""Group surviving mutants by whether the mutation could change behavior.

``mutmut results`` prints one flat list, and about three quarters of ours is
mutmut's string operator rewriting string *contents* — ``"not found"`` becomes
``"XXnot foundXX"`` or ``"NOT FOUND"``. Most of those are unkillable by design:
the tests assert on message substrings precisely so wording stays free to change
(see AGENTS.md), and the rest are case flips of things that are case-insensitive
anyway (HTTP header names and media types, Python codec names). Re-reading them
on every run buries the few survivors actually worth triaging.

They can't be suppressed at the source. ``do_not_mutate_patterns`` and
``# pragma: no mutate`` are both line-granular, and these lines also carry the
status code and the ``error`` key — both load-bearing, and both places where real
gaps have been found. So the split happens at report time instead.

Nothing is hidden. String-content mutants are still listed, just grouped and
after the structural ones, because a mutated string *can* be behavioral: a bogus
header name or a rewritten allowed-origin literal lands in this group too. The
grouping is a reading order, not a suppression list.
"""

from __future__ import annotations

import re
import sys
from collections import Counter, defaultdict

from mutmut.__main__ import (
    get_diff_for_mutant,
    status_by_exit_code,
    walk_mutatable_files,
)
from mutmut.configuration import Config
from mutmut.mutation.data import SourceFileMutationData

# A string literal, single or double quoted, with escapes. Blanking these leaves
# the code *around* the strings, which is what tells the two mutation classes
# apart. A regex rather than tokenize() because a diff line is a fragment and may
# not tokenize on its own.
_STRING = re.compile(r"""("(?:[^"\\]|\\.)*")|('(?:[^'\\]|\\.)*')""")


def _changed_lines(diff: str) -> tuple[list[str], list[str]]:
    """The removed and added source lines of a mutant's diff, minus file headers."""
    removed = [
        ln[1:] for ln in diff.splitlines() if ln.startswith("-") and ln[:3] != "---"
    ]
    added = [
        ln[1:] for ln in diff.splitlines() if ln.startswith("+") and ln[:3] != "+++"
    ]
    return removed, added


def _is_string_content_only(diff: str) -> bool:
    """Whether the mutation changed nothing but the contents of a string literal."""
    removed, added = _changed_lines(diff)
    if len(removed) != 1 or len(added) != 1:
        return False
    return _STRING.sub('""', removed[0]) == _STRING.sub('""', added[0])


def main() -> int:
    Config.ensure_loaded()

    survived: dict[bool, list[tuple[str, str]]] = defaultdict(list)
    other: list[tuple[str, str]] = []
    killed = 0

    for path in walk_mutatable_files():
        data = SourceFileMutationData(path=path)
        data.load()
        for name, exit_code in data.exit_code_by_key.items():
            status = status_by_exit_code[exit_code]
            if status == "killed":
                killed += 1
                continue
            if status != "survived":
                other.append((name, status))
                continue
            diff = get_diff_for_mutant(name, path=path)
            survived[_is_string_content_only(diff)].append((name, diff))

    structural = sorted(survived[False])
    stringy = sorted(survived[True])

    if structural:
        print(f"\nStructural — triage these ({len(structural)}):")
        for name, diff in structural:
            removed, added = _changed_lines(diff)
            print(f"  {name}")
            for line in removed:
                print(f"      - {line.strip()}")
            for line in added:
                print(f"      + {line.strip()}")

    if stringy:
        print(f"\nString contents only — wording and other literals ({len(stringy)}):")
        for function, count in Counter(
            name.rsplit("__mutmut_", 1)[0] for name, _ in stringy
        ).most_common():
            print(f"  {count:>4}  {function}")
        print("  (see one with: uv run mutmut show <mutant-name>)")

    if other:
        print(f"\nNeither killed nor survived ({len(other)}):")
        for name, status in sorted(other):
            print(f"  {status:>12}  {name}")

    if not structural and not stringy and not other:
        print("\nNo survivors.")
        return 0

    summary = [f"{killed} killed", f"{len(structural)} structural"]
    if stringy:
        summary.append(f"{len(stringy)} string-content")
    if other:
        summary.append(f"{len(other)} neither")
    print(f"\n{' · '.join(summary)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
