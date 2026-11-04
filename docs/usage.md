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

## Test and generated files

A saga always leaves test files and generated files out, so its chapters walk
through the code a person wrote rather than the tests and the machine output.
There is no flag to keep them.

Excluded files disappear from the saga entirely: no chapter covers them, and the
header's file and line counts leave them out. The header notes how many of each
were excluded (hover to list them), and the model is told their names, so it can
still see that, say, a module has tests or a lockfile was regenerated.

### Generated files

A file is generated when GitHub would collapse it in a pull request's diff. GitHub
decides with [Linguist](https://github.com/github-linguist/linguist), and saga
applies the same rules, judged at the head commit:

1. A `linguist-generated` attribute in the repo's `.gitattributes` decides
   outright. Mark a file generated with `linguist-generated`, or keep one that
   Linguist would otherwise treat as generated with `-linguist-generated`:

   ```gitattributes
   api/openapi/** linguist-generated
   package-lock.json -linguist-generated
   ```

   Only the repo's own `.gitattributes` files count, as on GitHub — not a global
   attributes file or `.git/info/attributes`.

2. Otherwise, Linguist's built-in rules decide. Some look at the path alone:
   lockfiles such as `uv.lock`, `poetry.lock`, `package-lock.json`,
   `pnpm-lock.yaml`, `Cargo.lock` and `composer.lock`, plus `node_modules/`,
   `__generated__/`, `*.designer.cs` and the Gradle and Maven wrappers. The rest
   read the file: Go's `// Code generated … DO NOT EDIT.` header, protobuf,
   Thrift and gRPC output, minified JavaScript and CSS, source maps, and more.
   Some familiar files are not on Linguist's list — `yarn.lock`, `Gemfile.lock`
   and `go.sum` among them — so saga keeps them. A deleted file has no contents
   at the head commit, so only `.gitattributes` and the path rules apply to it.

Saga's copy of the built-in rules is a port of Linguist's
[`generated.rb`](https://github.com/github-linguist/linguist/blob/767853446a7763ee1d1f04c8bdc4d2f92d834037/lib/linguist/generated.rb).
For a GitHub PR URL, the files these rules read are fetched through the GitHub
API, so there is still no checkout.

### Test files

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
