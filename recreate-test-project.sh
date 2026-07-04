#!/usr/bin/env bash
#
# recreate-test-project.sh — wipe and re-scaffold a throwaway zang project.
#
# Deletes the test project directory (if present) and re-creates it from
# scratch using the local zang build, then optionally builds and tests it.
# Handy for exercising the scaffolder end-to-end after code changes.
#
# Usage:
#   ./recreate-test-project.sh [name] [-- <extra zang new args>]
#
# Examples:
#   ./recreate-test-project.sh                 # default name
#   ./recreate-test-project.sh demo            # name the project "demo"
#   ./recreate-test-project.sh demo -- --python 3.12
#
# Env:
#   ZANG_TEST_DIR   parent dir to create the project under (default: ./.testbed)
#   NO_BUILD=1      skip 'zang build'
#   NO_TEST=1       skip 'zang test'

set -euo pipefail

# Resolve repo root to this script's location, so it works from anywhere.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_ROOT"

NAME="${1:-zangtest}"
if [[ $# -gt 0 ]]; then shift; fi
# Drop a leading "--" separator if present, pass the rest to 'zang new'.
if [[ "${1:-}" == "--" ]]; then shift; fi
EXTRA_ARGS=("$@")

TESTBED="${ZANG_TEST_DIR:-$REPO_ROOT/.testbed}"
TARGET="$TESTBED/$NAME"

# Pick the local zang. Prefer 'uv run --project', pinned to this repo, so it
# resolves to zang's own venv even when invoked from inside the scaffolded
# test project below (a bare 'uv run zang' would instead resolve against the
# nearest pyproject.toml -- the scaffolded project itself -- and fail).
if command -v uv >/dev/null 2>&1; then
    ZANG=(uv run --project "$REPO_ROOT" zang)
elif [[ -x "$REPO_ROOT/.venv/bin/zang" ]]; then
    ZANG=("$REPO_ROOT/.venv/bin/zang")
else
    ZANG=(zang)
fi

echo ">> Using zang: ${ZANG[*]}"

# 1. Delete any existing test project.
if [[ -e "$TARGET" ]]; then
    echo ">> Removing existing $TARGET"
    rm -rf "$TARGET"
fi
mkdir -p "$TESTBED"

# 2. Re-create it fresh. 'zang new' creates ./<name>/ under the cwd.
echo ">> Creating new project '$NAME' in $TESTBED ${EXTRA_ARGS:+(args: ${EXTRA_ARGS[*]})}"
( cd "$TESTBED" && "${ZANG[@]}" new "$NAME" "${EXTRA_ARGS[@]}" )

# 3. Optionally build and test the generated project.
if [[ "${NO_BUILD:-0}" != "1" ]]; then
    echo ">> Building $NAME"
    ( cd "$TARGET" && "${ZANG[@]}" build )
fi

if [[ "${NO_TEST:-0}" != "1" ]]; then
    echo ">> Testing $NAME"
    ( cd "$TARGET" && "${ZANG[@]}" test )
fi

echo ">> Done. Fresh project at: $TARGET"
