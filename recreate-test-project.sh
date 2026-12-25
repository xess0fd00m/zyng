#!/usr/bin/env bash
#
# recreate-test-project.sh — wipe and re-scaffold a throwaway zyng project.
#
# Deletes the test project directory (if present) and re-creates it from
# scratch using the local zyng build, then optionally builds and tests it.
# Handy for exercising the scaffolder end-to-end after code changes.
#
# Usage:
#   ./recreate-test-project.sh [name] [-- <extra zyng init args>]
#
# Examples:
#   ./recreate-test-project.sh                 # default name
#   ./recreate-test-project.sh demo            # name the project "demo"
#   ./recreate-test-project.sh demo -- --python 3.12
#
# Env:
#   ZYNG_TEST_DIR   parent dir to create the project under (default: ./.testbed)
#   NO_BUILD=1      skip 'zyng build' (wheel + sdist into dist/)
#   NO_TEST=1       skip 'zyng test'

set -euo pipefail

# Resolve repo root to this script's location, so it works from anywhere.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_ROOT"

NAME="${1:-zyngtest}"
if [[ $# -gt 0 ]]; then shift; fi
# Drop a leading "--" separator if present, pass the rest to 'zyng init'.
if [[ "${1:-}" == "--" ]]; then shift; fi
EXTRA_ARGS=("$@")

TESTBED="${ZYNG_TEST_DIR:-$REPO_ROOT/.testbed}"
TARGET="$TESTBED/$NAME"

# Pick the local zyng. Prefer 'uv run --project', pinned to this repo, so it
# resolves to zyng's own venv even when invoked from inside the scaffolded
# test project below (a bare 'uv run zyng' would instead resolve against the
# nearest pyproject.toml -- the scaffolded project itself -- and fail).
if command -v uv >/dev/null 2>&1; then
    ZYNG=(uv run --project "$REPO_ROOT" zyng)
elif [[ -x "$REPO_ROOT/.venv/bin/zyng" ]]; then
    ZYNG=("$REPO_ROOT/.venv/bin/zyng")
else
    ZYNG=(zyng)
fi

echo ">> Using zyng: ${ZYNG[*]}"

# 1. Delete any existing test project.
if [[ -e "$TARGET" ]]; then
    echo ">> Removing existing $TARGET"
    rm -rf "$TARGET"
fi
mkdir -p "$TESTBED"

# 2. Re-create it fresh. 'zyng init' creates ./<name>/ under the cwd.
echo ">> Creating new project '$NAME' in $TESTBED ${EXTRA_ARGS:+(args: ${EXTRA_ARGS[*]})}"
( cd "$TESTBED" && "${ZYNG[@]}" init "$NAME" "${EXTRA_ARGS[@]}" )

# 3. Optionally build and test the generated project.
if [[ "${NO_BUILD:-0}" != "1" ]]; then
    echo ">> Building $NAME"
    ( cd "$TARGET" && "${ZYNG[@]}" build )
fi

if [[ "${NO_TEST:-0}" != "1" ]]; then
    echo ">> Testing $NAME"
    ( cd "$TARGET" && "${ZYNG[@]}" test )
fi

echo ">> Done. Fresh project at: $TARGET"
