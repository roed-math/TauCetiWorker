#!/usr/bin/env bash
# Run tests/loop_subject.py $RUNS times, $PAR at a time, beside one CPU hog per core.
set -u
export TAUCETI_GITHUB_STATE_URL="" TAUCETI_BACKGROUND_CLEANUP=off
PY="$(uv run python -c 'import sys; print(sys.executable)')"
export PATH="$(dirname "$PY"):$PATH" PY
mkdir -p out
hogs=()
for _ in $(seq "$(nproc)"); do "$PY" -c 'while True: pass' & hogs+=($!); done
seq "$RUNS" | xargs -P "$PAR" -I{} bash -c '"$PY" tests/loop_subject.py >out/$1.log 2>&1; echo "$? $1" >>out/rc' _ {}
kill "${hogs[@]}"
failed=$(awk '$1 != 0' out/rc | wc -l)
echo "== $VARIANT: $failed of $(wc -l <out/rc) runs failed (nproc $(nproc), $PAR at a time)"
echo "== failing tests:"
grep -h -E '^(FAIL|ERROR): ' out/*.log | sed 's/ (.*//' | sort | uniq -c
echo "== errors:"
grep -h -E '^[A-Za-z]+Error: ' out/*.log | sort | uniq -c
for f in $(awk '$1 != 0 {print $2}' out/rc | head -3); do echo "== out/$f.log"; cat "out/$f.log"; done
echo "$VARIANT $failed/$(wc -l <out/rc)" >>"$GITHUB_STEP_SUMMARY"
