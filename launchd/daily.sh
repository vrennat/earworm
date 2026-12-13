#!/usr/bin/env bash
# Daily episode producer — composed entirely from the stock earworm CLI. The
# com.earworm.daily launchd agent runs this once a day. It reproduces the
# intended "ensure topics, then run a few" behavior WITHOUT any custom CLI flag:
#
#   1. reset-stale   requeue any topic stuck 'running' from a killed prior run
#   2. autogen       top the queue up to EPISODES_PER_DAY pending topics
#   3. run x N       drain exactly EPISODES_PER_DAY pending topics -> N scripts
#
# The always-on `watch` daemon renders + publishes the resulting scripts, so this
# yields EPISODES_PER_DAY new episodes per day. autogen is only asked for the
# shortfall, so the queue can't grow unbounded; it over-proposes against that
# shortfall (see autogen._CANDIDATE_MARGIN) so semantic-dedup attrition still
# clears the quota, and any surplus survivor banks as a small buffer that covers a
# later day when the dedup judge rejects every candidate.
set -u

# How many episodes to produce per daily run. Drives BOTH the autogen top-up
# (step 2 asks for exactly the shortfall) and the drain count (step 3), so this is
# the only number to change.
EPISODES_PER_DAY=1

EARWORM_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB="$EARWORM_DIR/earworm.db"

cd "$EARWORM_DIR" || exit 1

# Never execute the generated .venv/bin/earworm shebang directly. Homebrew
# removed the Python it pointed at in July 2026, which left both launchd jobs
# failing before Python could start. `uv run --locked` detects that shape and
# recreates the environment from uv.lock using uv's managed Python.
UV="$(command -v uv || true)"
if [ -n "${EARWORM_PYTHON:-}" ]; then
    # Badlands uses the pinned Qwen environment, shared with its disposable
    # narrator process. Do not uv-sync away those separate GPU dependencies.
    EARWORM=("$EARWORM_PYTHON" -m earworm.cli)
elif [ -z "$UV" ]; then
    echo "[daily] uv is not on launchd's PATH; run launchd/install.sh" >&2
    exit 78  # EX_CONFIG
else
    EARWORM=("$UV" run --project "$EARWORM_DIR" --locked earworm)
fi

# 1. Crash recovery: a SIGKILLed prior run leaves its topic 'running' and
#    next_pending() ignores 'running' rows, so it would be orphaned. Requeue it.
if ! "${EARWORM[@]}" reset-stale; then
    echo "[daily] reset-stale failed; stopping" >&2
    exit 1
fi

# 2. Top up to the day's quota. autogen only fires for the shortfall, so the
#    buffer can't grow unbounded. sqlite3 ships with macOS; the db path is fixed
#    by project_root() (repo root).
count_pending() {
    if ! pending="$(/usr/bin/sqlite3 "$DB" "SELECT COUNT(*) FROM topics WHERE status='pending';")"; then
        echo "[daily] pending-topic query failed; stopping" >&2
        return 1
    fi
    if ! [[ "$pending" =~ ^[0-9]+$ ]]; then
        echo "[daily] invalid pending-topic count; stopping" >&2
        return 1
    fi
}
count_pending || exit 1
need=$(( EPISODES_PER_DAY - ${pending:-0} ))
if [ "$need" -gt 0 ]; then
    echo "[daily] $pending pending, need $EPISODES_PER_DAY -> autogen --count $need"
    if ! "${EARWORM[@]}" autogen --count "$need"; then
        echo "[daily] autogen failed; stopping before run" >&2
        exit 1
    fi
    count_pending || exit 1
    if [ "$pending" -lt "$EPISODES_PER_DAY" ]; then
        echo "[daily] insufficient screened topics after autogen; stopping before run" >&2
        exit 1
    fi
else
    echo "[daily] $pending pending topic(s) in queue (>= $EPISODES_PER_DAY) -> draining $EPISODES_PER_DAY"
fi

# 3. Drain exactly EPISODES_PER_DAY, one at a time. Each `earworm run` takes the
#    oldest pending topic. A failed run (pipeline error or a dry queue if autogen
#    produced nothing) is logged and counted; we keep going and surface a non-zero
#    exit to launchd if any of them failed.
failed=0
for i in $(seq 1 "$EPISODES_PER_DAY"); do
    echo "[daily] run $i/$EPISODES_PER_DAY"
    if ! "${EARWORM[@]}" run; then
        echo "[daily] run $i/$EPISODES_PER_DAY failed" >&2
        failed=$(( failed + 1 ))
    fi
done

if [ "$failed" -gt 0 ]; then
    echo "[daily] $failed of $EPISODES_PER_DAY run(s) failed" >&2
    exit 1
fi
echo "[daily] produced $EPISODES_PER_DAY script(s)"
