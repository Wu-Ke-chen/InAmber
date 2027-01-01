#!/bin/sh
# Developer check: prepare the environment, run the tests, run pyflakes and Ruff (warnings and format).
# Usage: sh tools/check.sh [--gui]
# Tests run on a virtual display (xvfb-run); --gui uses the current DISPLAY, so test windows open on it.
# Last line: "CHECK tests=N skipped=M lint=K -> PASS|FAIL", exit status 0|1. CHECK_TIMEOUT: seconds (default 480).
# CI: when it is not empty (a merge check or CI service sets it), skipped tests make the result FAIL.
# Never runs sudo, apt or pip (uv may fetch the locked Ruff into .venv). No "set -e": a failing step still has to reach that last line.
case "$*" in
    "") gui= ;;
    --gui) gui=1 ;;
    *) echo "usage: sh tools/check.sh [--gui]" >&2; exit 2 ;;
esac
unset CDPATH    # with it set, cd may go somewhere else
# A git that runs this script (a hook, "rebase --exec", "bisect run") points every git command at its own repository
# through these: the tests' git, in its throw-away repositories, then changed that one. tests/common.py drops them too.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_PREFIX GIT_CONFIG_PARAMETERS
cd "$(dirname "$0")/.." || exit 1

# The bundled runtime, prepared the way start.sh does it (keep in sync with start.sh): not below a path with ':', one
# unpacking at a time (the same lock), the stamp written last, so an interrupted unpacking starts over, and a bundle
# newer than the stamp means the project was updated.
ARCH=$(uname -m)
BUNDLE="bundled-runtime/linux-$ARCH.tar.gz"
RUNTIME=".runtime/$ARCH"
# The bundled Python finds its libraries through a colon-separated list: a ':' in the folder path splits it in two.
case "$(pwd -P)" in
    *:*)
        echo "the bundled runtime cannot start below a path with ':': $(pwd -P)"
        echo "CHECK tests=0 skipped=0 lint=n/a -> FAIL"; exit 1 ;;
esac
# -nt is not in the older POSIX test, but dash, bash and busybox's sh all have it.
# shellcheck disable=SC3013
unpacked() { [ -f "$RUNTIME/.unpacked" ] && ! [ "$BUNDLE" -nt "$RUNTIME/.unpacked" ]; }
if ! unpacked; then
    # Two runs, or a run and a launch, must not unpack into the same folder together. mkdir is atomic: one takes the
    # lock, the other waits and then finds the runtime ready. A lock whose holder is gone is taken over, as is one held
    # for over 2 minutes.
    LOCK="$RUNTIME.lock"
    mkdir -p .runtime 2>/dev/null
    mine=
    waited=0
    while :; do
        if mkdir "$LOCK" 2>/dev/null; then mine=1; break; fi
        [ -d "$LOCK" ] || break                 # nobody holds it: the folder cannot be written (said below)
        holder=
        read -r holder 2>/dev/null < "$LOCK/pid"
        if { [ -n "$holder" ] && ! kill -0 "$holder" 2>/dev/null; } || [ "$waited" -ge 120 ]; then
            rm -rf "$LOCK"
        fi
        sleep 1
        waited=$((waited + 1))
    done
    if [ -n "$mine" ]; then
        echo $$ > "$LOCK/pid"
        trap 'rm -rf "$LOCK"' EXIT
        trap 'exit 1' HUP INT TERM
    fi
    if ! unpacked; then                         # the one that held the lock may have done it
        echo "Unpacking $BUNDLE ..."
        rm -rf "${RUNTIME:?}"
        link="--exclude=./lib/*/_sysconfigdata__$ARCH-linux-gnu.py"    # the bundle's one symbolic link: see start.sh
        if ! { mkdir -p "$RUNTIME" && { tar -xzf "$BUNDLE" -C "$RUNTIME" "$link" 2>/dev/null ||
                tar -xzf "$BUNDLE" -C "$RUNTIME"; } && : > "$RUNTIME/.unpacked"; }; then
            echo "cannot unpack $BUNDLE"; echo "CHECK tests=0 skipped=0 lint=n/a -> FAIL"; exit 1
        fi
    fi
    if [ -n "$mine" ]; then
        rm -rf "$LOCK"
        trap - EXIT HUP INT TERM
    fi
fi

# A linked worktree lacks the untracked yt-dlp and ffmpeg: link those of the main worktree (git lists it first).
main=$(git worktree list --porcelain 2>/dev/null | sed -n '1s/^worktree //p')
if [ -n "$main" ] && [ "$main" != "$(pwd -P)" ]; then
    for tool in yt-dlp ffmpeg; do
        if [ -e "$tool" ] || [ -L "$tool" ]; then continue; fi    # never replace what is there
        if [ -e "$main/$tool" ]; then ln -s "$main/$tool" "$tool" && echo "Linked $tool -> $main/$tool"
        else echo "warning: $tool is missing, here and in $main"; fi
    done
fi

log=$(mktemp) || exit 1
trap 'rm -f "$log"' EXIT
trap 'exit 1' HUP INT TERM    # so that the log is removed when interrupted, too
limit=${CHECK_TIMEOUT:-480}
# A hung run gets SIGABRT, on which faulthandler prints where every thread is.
# By itself timeout moves to its own process group, where Ctrl+C and a caller stopping this group cannot reach it;
# --foreground keeps it here. The price: on timeout only python itself gets the ABRT, not its child processes.
set -- timeout --foreground -s ABRT "$limit" "$RUNTIME/bin/python" -X faulthandler -m unittest discover -s tests
if [ -z "$gui" ] && command -v xvfb-run >/dev/null 2>&1; then
    set -- env -u WAYLAND_DISPLAY -u DBUS_SESSION_BUS_ADDRESS xvfb-run -a "$@"
elif [ -z "$gui" ]; then
    echo "GUI tests will be skipped; install xvfb: sudo apt install xvfb"
    set -- env -u DISPLAY -u WAYLAND_DISPLAY -u DBUS_SESSION_BUS_ADDRESS "$@"
fi
# No core dump when the time limit aborts the tests. A limit of 0 does not stop it: RLIMIT_CORE is not applied to a
# piped core handler (e.g. systemd-coredump); the kernel skips the dump only when the limit is exactly 1 byte.
prlimit --core=1:1 --pid "$$"
echo "Running the tests (about 2 minutes) ..."
"$@" >"$log" 2>&1
status=$?

# Tcl may print noise after unittest's summary: find the summary lines, do not just read the end of the log.
tests=$(sed -n 's/^Ran \([0-9][0-9]*\) tests\{0,1\} in .*/\1/p' "$log" | tail -n 1)
result=$(grep -a -E '^(OK|FAILED)( \(|$)' "$log" | tail -n 1)
skipped=$(printf '%s\n' "$result" | sed -n 's/.*skipped=\([0-9][0-9]*\).*/\1/p')
skipped=${skipped:-0}
passed=
if [ "$status" -eq 0 ] && [ -n "$tests" ] && ! grep -a -q '^NO TESTS RAN' "$log"; then
    case $result in OK*) passed=1 ;; esac
fi
if [ -n "$passed" ]; then tail -n 5 "$log"; else cat "$log"; fi
if [ "$status" -eq 124 ]; then echo "tests timed out after $limit s"; fi

# Lint: pyflakes, and the Ruff version locked in uv.lock with the settings of pyproject.toml. $lint counts the
# warnings of both, and each file that is not formatted.
lint=0
missing=
add_warnings() {    # prints the report of a linter that failed and counts its warnings
    printf '%s\n' "$1"
    found=$(printf '%s\n' "$1" | grep -c -E '^(inamber|tests)/[^:]+:[0-9]+:')    # one such line each
    [ "$found" -gt 0 ] || found=1    # a failure that names no line (a broken config) still counts
    lint=$((lint + found))
}
# A missing linter and a warning both exit 1, so ask for its version first. An activated .venv puts its own python3,
# without pyflakes, first on PATH: the system's has it, as the package python3-pyflakes.
python=python3
"$python" -m pyflakes --version >/dev/null 2>&1 || python=/usr/bin/python3
if ! "$python" -m pyflakes --version >/dev/null 2>&1; then
    echo "pyflakes is not available; install it: sudo apt install python3-pyflakes"
    missing=1
elif ! report=$("$python" -m pyflakes inamber tests 2>&1); then
    add_warnings "$report"
fi
if ! uv run --frozen ruff --version >/dev/null 2>&1; then
    echo "ruff is not available; install uv (https://docs.astral.sh/uv/), then run: uv sync"
    missing=1
else
    if ! report=$(uv run --frozen ruff check --no-cache --output-format concise inamber tests 2>&1); then
        add_warnings "$report"
    fi
    if ! report=$(uv run --frozen ruff format --no-cache --check --output-format concise inamber tests 2>&1); then
        add_warnings "$report"
        echo "to format them: uv run ruff format inamber tests"
    fi
fi
if [ -n "$missing" ]; then lint=n/a; fi

if [ "$skipped" -gt 0 ]; then
    echo "Tests were skipped. Likely causes: no display (is xvfb installed?) or no real yt-dlp in the project folder."
fi
verdict=FAIL
if [ -n "$passed" ] && [ "$lint" = 0 ]; then verdict=PASS; fi
# Where CI is set, as in the merge gate, a skipped test is an unchecked one and must not get through.
if [ -n "$CI" ] && [ "$skipped" -gt 0 ]; then
    echo "CI is set, so skipped tests count as a failure."
    verdict=FAIL
fi
echo "CHECK tests=${tests:-0} skipped=$skipped lint=$lint -> $verdict"
[ "$verdict" = PASS ]
