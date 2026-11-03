---
title: Usage
nav_order: 3
---

# Usage

From inside the repo, on the branch you want to review:

```sh
saga
```

From inside the repo, reviewing a different branch:

```sh
saga --base main --head my-feature -o saga.html --open
```

Run it from anywhere with `--repo`:

```sh
saga --repo ~/src/some-project --base main --head my-feature -o out.html
```

## From a GitHub PR URL

Point saga straight at a pull request by passing its URL as the first argument.
No checkout is needed and it works from any directory:

```sh
saga https://github.com/owner/repo/pull/5
saga https://github.com/owner/repo/pull/5 --model openai/gpt-4o -o pr5.html
```

This fetches the PR's diff, commits, and branch names with the
[`gh`](https://cli.github.com) CLI (so `gh` must be installed and authenticated),
then builds the saga exactly as it would for a local branch. In this mode the PR
defines the change set, so `--base`, `--head`, and `--repo` are ignored.

## Flags

All flags are documented in `saga --help`, the following flags apply to local and GitHub usage.



| Flag                     | Default                     | Meaning                                                                                                                                                              |
| ------------------------ | --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--base`                 | auto-detected               | Base ref to diff against (defaults to the repo's default branch, e.g. `origin/main`); local mode only                                                                |
| `--head`                 | current branch              | Head ref to walk through; local mode only                                                                                                                            |
| `--intent PATH`          | —                           | Optional plan/spec describing the change's intent, for plan-aware narration and deviation flagging                                                                   |
| `--model`                | `anthropic/claude-opus-4-8` | `provider/model` string (see [Providers]({% link providers.md %})); also `$SAGA_MODEL`                                                                               |
| `-o, --output`           | `saga.html`                 | Output file                                                                                                                                                          |
| `--repo`                 | cwd                         | A path inside the target git repo; local mode only                                                                                                                   |
| `--open` / `--no-open`   | on                          | Open the result in a browser (the served URL when serving, else the `file://` page)                                                                                  |
| `--serve` / `--no-serve` | on                          | On an interactive terminal, serve the saga after generating so comments save into the file (see [Reviewing]({% link reviewing.md %})); `--no-serve` writes and exits |

## Test files

A saga always leaves test files out, so its chapters walk through the code under
test rather than the tests themselves. There is no flag to keep them.

Test files disappear from the saga entirely: no chapter covers them, and the
header's file and line counts leave them out. The header notes how many were
excluded (hover to list them), and the model is told their names, so it can still
see that, say, a module has tests.

A file is a test file when its name — or the name of a directory it sits in —
matches one of these patterns. Matching is case-sensitive, and a renamed file is
judged by its new name.

| Ecosystem             | Patterns                                                                                   |
| --------------------- | ------------------------------------------------------------------------------------------ |
| Python                | `test_*.py`, `*_test.py`, `conftest.py`                                                    |
| JavaScript/TypeScript | `*.test.*` and `*.spec.*` for `js jsx mjs cjs ts tsx mts cts`; `__tests__`, `__mocks__`, `__snapshots__` |
| Go                    | `*_test.go`                                                                                |
| Ruby                  | `*_spec.rb`, `*_test.rb`                                                                   |
| JVM, .NET, PHP, Swift | `*Test.java`, `*Tests.java`, `*Test.kt`, `*Tests.kt`, `*Test.cs`, `*Tests.cs`, `*Test.php`, `*Tests.swift` |
| Elixir, Dart          | `*_test.exs`, `*_test.dart`                                                                |

Plain `tests/` and `test/` directories are not on the list, because some projects
keep real code under them (Django's `django/test/`, for example). A helper or
fixture there that matches no pattern stays in the saga, in the chapter of the
code it supports.

## As a Claude Code skill

The `skills/` directory contains a Claude Code skill. To install it:

```sh
cp -R "$(pwd)/skills" ~/.claude/skills/saga
```

- **`saga`** — say **"/saga"** (or "give me a walkthrough of this branch") to generate a
  saga. It resolves the base/head refs and runs the tool for you.
