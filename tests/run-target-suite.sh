#!/usr/bin/env bash
#
# tests/run-target-suite.sh — launch a long-running test run in the background
# so an interactive/tooling per-command timeout can never abort a full-suite
# verification (the whole local 1710 baseline and the whole cloud-target run
# each exceed ~30s).
#
# The ONLY caller is the test harness / operator — this script is not imported
# by any test, does not ship credentials, and does not touch anything outside
# /tmp + the given pytest args.
#
# Usage:
#   SIPP_TEST_TARGET=cloud tests/run-target-suite.sh tests/unit tests/compliance -q
#   SIPP_TEST_TARGET=cloud SIPP_RUN_CMD="python3 tests/test_api_endpoints.py" \
#     tests/run-target-suite.sh          # standalone script (not pytest)
#
# Callback (instead of polling for completion):
#   SIPP_TARGET_DONE_CMD="notify-send 'suite done'" \
#     tests/run-target-suite.sh tests/unit -q
#   SIPP_TARGET_DONE_CMD="curl -fsS -d rc=\$SIPP_TARGET_RC -d log=\$SIPP_TARGET_LOG \
#     https://hooks.example/out" tests/run-target-suite.sh tests/unit -q
#
# Behaviour:
#   - runs the command detached (setsid, stdin from /dev/null),
#   - writes stdout+stderr to /tmp/sipp-target-suite.<timestamp>.pid.log,
#   - prints PID + log path, then exits immediately.
#   - on completion ALWAYS writes the exit sentinel <log>.exit (0/1/...) so a
#     watcher can check for it once instead of polling the process, and, when
#     SIPP_TARGET_DONE_CMD is set, invokes it (detached) with the environment
#     SIPP_TARGET_LOG and SIPP_TARGET_RC exported. Callback stdout/stderr goes
#     to <log>.callback.log.
#   - when the command is pytest, ALSO appends --progress-file=<log>.progress so
#     the live-progress file lands beside the log automatically. Watch it with:
#         tail -f "$LOG.progress"      # one line per terminal test outcome
#         tail -1 "$LOG.progress"      # summary line = the verdict
#
# Wait without polling (any of these — each blocks until the run is done):
#   inotifywait -q -e close_write "$LOG.exit"      # event-driven, kernel-level
#   tail --pid="$PID" -f /dev/null                 # event-driven process wait
#   while [ ! -f "$LOG.exit" ]; do sleep 5; done   # cheap existence check
set -euo pipefail

# Unique log per invocation: PID suffix prevents two launches in the same second
# from clobbering each other's log (a real bug seen when four runs started
# together and interleaved into one file).
LOG="${SIPP_TARGET_LOG:-/tmp/sipp-target-suite.$(date +%Y%m%dT%H%M%S).$$.log}"
TARGET="${SIPP_TEST_TARGET:-local}"
CMD="${SIPP_RUN_CMD:-python3 -m pytest}"
DONE_CMD="${SIPP_TARGET_DONE_CMD:-}"

# Auto-wire --progress-file when the command is a *pytest* run (the default
# `python3 -m pytest`, or an explicit `pytest ...`) AND the operator did not
# already pass the flag. Standalone `python3 tests/script.py` runs do NOT get it
# — they don't accept pytest options. The live-progress file then lands beside
# the log, giving one line per terminal test outcome for tail -f. The default
# usage `tests/run-target-suite.sh tests/unit -q` needs no extra flags.
if [[ "$CMD" == *" -m pytest"* || "$CMD" == *pytest* ]] \
  && [[ " $* " != *"--progress-file="* ]]; then
  set -- "$@" --progress-file="$LOG.progress"
fi

echo "  Target : SIPP_TEST_TARGET=$TARGET"
echo "  Cmd    : $CMD $*"
echo "  Log    : $LOG"
echo "  DoneCmd: ${DONE_CMD:-none} (sentinel: $LOG.exit)"

# Detached launch, wrapped so it records the real exit code (sentinel) and fires
# the completion callback (if configured) when the run finishes. `$CMD`/`$DONE_CMD`
# are transported via environment variables (not string interpolation) so arbitrary
# quotes inside the operator's command/callback survive intact.
setsid env \
  SIPP_TEST_TARGET="$TARGET" \
  SIPP_CMD="$CMD" \
  SIPP_DONE_CMD="$DONE_CMD" \
  SIPP_LOG="$LOG" \
  bash -c '
    $SIPP_CMD "$@"
    rc=$?
    printf "%s\n" "$rc" > "$SIPP_LOG.exit"
    if [ -n "$SIPP_DONE_CMD" ]; then
      SIPP_TARGET_LOG="$SIPP_LOG" SIPP_TARGET_RC="$rc" \
        setsid bash -c "$SIPP_DONE_CMD" > "$SIPP_LOG.callback.log" 2>&1 &
    fi
    exit "$rc"
  ' _ "$@" > "$LOG" 2>&1 < /dev/null &
PID=$!

echo "  PID    : $PID"
echo "  Poll   : tail -f $LOG   (or wait on $LOG.exit / tail --pid=$PID -f /dev/null)"