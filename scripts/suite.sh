#!/usr/bin/env bash
# Runs one shard of the suite as several `python3 -m unittest` processes at once: check.yml's
# `suite` jobs (2026-11-25). A shard's one process sat half idle on its runner's four CPUs (a
# local shard 1/6: 404 s wall, 221 s of CPU; most tests wait on a fake OpenCode, a runner or a
# server), and the slowest of the six shards was every pull request's wait: its unittest step 6.5
# to 10 minutes, the check 9.5 to 10.5, nearly all of ship.sh's wait. Four processes on four
# CPUs ran that shard in 142 s, every test passing; eight in 111 s, the tail then one process's
# slow tests.
#
#   scripts/suite.sh K/N P    shard K of N (tests/__init__.py, WB_TEST_SHARD) in P processes
#   scripts/suite.sh 1/1 4    the whole suite in four
#
# Process j runs shard K+N*(j-1) of N*P: every test of discovery's i-th place with i mod N = K-1
# runs once, in exactly one process, as in one `WB_TEST_SHARD=K/N python3 -m unittest`. Each
# writes its own log, printed whole as it ends (interleaved, unittest's tracebacks would mix),
# under a header naming its WB_TEST_SHARD, so a failure reproduces with that shard alone. A
# cancelled job prints every log so far: a cancel that reported nothing is #950's lesson.
# A test that failed gets one more run, alone, in a fresh process (SUITE_RETRY_MAX of them at most,
# 5 by default; never a hung test or one that failed to load): passing there, the shard passes, and
# each is named as flaky in a ::warning and the job's summary, so a flake is seen and fixed, never
# hidden, and never holds a pull request (the owner, 2026-12-04: a flaky test held the README's
# pull request; "make it robust, keep it fast"). It costs nothing when every test passes.
# SUITE_DEADLINE=S: past S seconds the shard dumps every test process's stack (faulthandler on
# SIGUSR1, tests/__init__.py) and the process tree, prints every log and fails, before the job's
# own timeout cancels it unnamed: fixes-r1's shard 4 ran 35 minutes, cancelled with nothing said
# of where (2026-12-04). The deadline is this script's alone: its test processes run without
# SUITE_DEADLINE, which in a `python3 -m unittest` of its own stops that process at S
# (tests/__init__.py), before this script could dump the process tree and print the logs.
# Exit 1 if any process failed (each one's status, never through a pipe), 64 on bad arguments
# or a bash older than 5.1 (wait -n -p): macOS's is 3.2, where the nightly's run of this script's
# test failed every process as "wait failed" (its review, 2026-11-25). check.yml runs it on Linux.
set -uo pipefail
if [ "${BASH_VERSINFO[0]}" -lt 5 ] || { [ "${BASH_VERSINFO[0]}" -eq 5 ] && [ "${BASH_VERSINFO[1]}" -lt 1 ]; }; then
  echo "scripts/suite.sh needs bash 5.1 or newer (wait -n -p), not $BASH_VERSION" >&2; exit 64
fi

shard=${1:-} procs=${2:-}
if ! [[ $procs =~ ^[1-9][0-9]*$ ]] || ! [[ $shard =~ ^([0-9]+)/([0-9]+)$ ]]; then
  echo "usage: scripts/suite.sh K/N P" >&2; exit 64
fi
k=$((10#${BASH_REMATCH[1]})) n=$((10#${BASH_REMATCH[2]}))  # the last match's, the shard's; 08 is 8, not octal
if [ "$k" -lt 1 ] || [ "$k" -gt "$n" ]; then
  echo "scripts/suite.sh: K/N with 1 <= K <= N, not $shard" >&2; exit 64
fi

deadline=${SUITE_DEADLINE:-0}
unset SUITE_DEADLINE
logs=$(mktemp -d)
timer=
trap 'rm -rf "$logs"; [ -z "$timer" ] || kill "$timer" 2>/dev/null' EXIT
pids=() names=()
for j in $(seq 1 "$procs"); do
  sub=$((k + n * (j - 1)))/$((n * procs))
  names+=("$sub")
  WB_TEST_SHARD=$sub python3 -m unittest > "$logs/$j" 2>&1 &
  pids+=($!)
done
echo "shard $shard: $procs processes, WB_TEST_SHARD ${names[*]}"

shown=()
show() {  # $1: index, $2: status
  [ -z "${shown[$1]:-}" ] || return 0
  shown[$1]=1
  echo "=== WB_TEST_SHARD=${names[$1]}: $2"
  cat "$logs/$(($1 + 1))"
}
cancelled() {
  for i in "${!pids[@]}"; do kill "${pids[$i]}" 2>/dev/null; done
  for i in "${!pids[@]}"; do show "$i" "cancelled"; done
  exit 1
}
trap cancelled INT TERM
overdue() {  # SUITE_DEADLINE passed: name where each process is before stopping it
  echo "scripts/suite.sh: shard $shard still running after ${deadline}s: every process's stack, then its log"
  for i in "${!pids[@]}"; do kill -USR1 "${pids[$i]}" 2>/dev/null; done
  sleep 2  # faulthandler writes each stack to its process's log
  ps -eo pid,ppid,etime,args --forest 2>/dev/null || ps -ef  # what each test started, too
  for i in "${!pids[@]}"; do kill "${pids[$i]}" 2>/dev/null; done
  for i in "${!pids[@]}"; do show "$i" "past SUITE_DEADLINE"; done
  exit 1
}
trap overdue USR2
if [[ $deadline =~ ^[1-9][0-9]*$ ]]; then
  # no stdio of the shard's (a sleep holding its stdout pipe kept a caller's read open: the
  # tests' own suite.sh under check.yml's SUITE_DEADLINE, 2026-12-04), and its sleep ends with it
  ( exec </dev/null >/dev/null 2>&1
    sleep "$deadline" & nap=$!
    trap 'kill "$nap"; exit 0' TERM
    wait "$nap" && kill -USR2 $$ ) &
  timer=$!
fi

rc=0 failed=()
running=("${!pids[@]}")
while [ "${#running[@]}" -gt 0 ]; do
  # whichever ends first is printed first: a failure shows before the slowest process is done
  rest=()
  for i in "${running[@]}"; do rest+=("${pids[$i]}"); done
  ended=
  wait -n -p ended "${rest[@]}"; status=$?
  [ -n "$ended" ] || { echo "scripts/suite.sh: wait failed ($status)" >&2; cancelled; }
  still=()
  for i in "${running[@]}"; do
    if [ "${pids[$i]}" = "$ended" ]; then
      [ "$status" -eq 0 ] || { rc=1; failed+=("$i"); }
      show "$i" "exit $status"
    else
      still+=("$i")
    fi
  done
  running=("${still[@]}")
done
[ "$rc" -eq 0 ] && exit 0

# A failed test's one retry, alone (the header): every failed process's FAIL/ERROR ids, unless one
# hung, failed to load or a process failed with no test named (a crash): those fail as they are.
ids=() retry=1
for i in "${failed[@]}"; do
  f="$logs/$((i + 1))"
  grep -q "hung past WB_TEST_HANG_SECS" "$f" && retry=0
  n=0
  while IFS= read -r id; do
    case "$id" in unittest.*|'') retry=0 ;; *) ids+=("$id"); n=$((n + 1)) ;; esac
  done < <(sed -nE 's/^(FAIL|ERROR): (test[A-Za-z0-9_]*) \(([A-Za-z0-9_.]+)\).*/\2 \3/p' "$f" |
           while read -r name inner; do  # 3.11: (module.Class.test); before: (module.Class)
             case "$inner" in *".$name") echo "$inner" ;; *) echo "$inner.$name" ;; esac
           done | sort -u)
  [ "$n" -gt 0 ] || retry=0  # a crash, or a failure outside any test
done
mapfile -t ids < <(printf '%s\n' "${ids[@]}" | sort -u | sed '/^$/d')
max=${SUITE_RETRY_MAX:-5}
if [ "$retry" -eq 1 ] && [ "${#ids[@]}" -gt 0 ] && [ "${#ids[@]}" -le "$max" ]; then
  echo "=== retry, alone: ${ids[*]}"
  env -u WB_TEST_SHARD python3 -m unittest "${ids[@]}" > "$logs/retry" 2>&1; status=$?
  cat "$logs/retry"
  if [ "$status" -eq 0 ]; then
    for id in "${ids[@]}"; do
      echo "::warning title=Flaky test::$id failed in shard $shard, then passed alone on a retry"
      [ -z "${GITHUB_STEP_SUMMARY:-}" ] || echo "- flaky: \`$id\` (shard $shard): failed, then passed alone" >> "$GITHUB_STEP_SUMMARY"
    done
    exit 0
  fi
fi
exit "$rc"
