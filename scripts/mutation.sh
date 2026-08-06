#!/usr/bin/env bash
#
# Mutation-test the code and report the surviving mutants. Experimental — this
# is NOT part of scripts/check.sh or CI; run it when you want a signal on test
# quality rather than test presence.
#
# mutmut mutates the files matched by `only_mutate` in pyproject.toml, runs the
# suite against each mutant, and reports the ones the tests failed to kill. A
# survivor is a change to the code no test objects to.
#
#   scripts/mutation.sh                      # mutate everything configured
#   scripts/mutation.sh saga.model.parse_hunks   # one function
#
# Survivors are grouped by mutation_report.py rather than listed flat, so the ones
# worth triaging aren't buried in string-literal rewrites. Browse interactively
# afterwards with `uv run mutmut browse`.

set -euo pipefail

cd "$(dirname "$0")/.."

printf '\033[1;34m==>\033[0m %s\n' "Running mutation tests"
uv run --group mutation mutmut run "$@"

printf '\033[1;34m==>\033[0m %s\n' "Surviving mutants"
if [ "$#" -gt 0 ]; then
    printf '    note: a filtered run leaves every other mutant untested, and mutmut\n'
    printf '          reports an untested mutant as survived. Only trust a full run.\n'
fi
uv run --group mutation python scripts/mutation_report.py
