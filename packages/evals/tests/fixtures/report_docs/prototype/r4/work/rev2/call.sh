#!/bin/bash
D=/opt/3tears/.claude/wt/rk-w2-proto/packages/evals/tests/fixtures/report_docs/prototype/r4/work/rev2
n=$(( $(cat $D/count) + 1 )); echo $n > $D/count
printf '%s\n' "$1" > $D/call_$n.json
cd /opt/3tears/.claude/wt/rk-analyst && uv run python -m packages.evals.tests.fixtures.report_plans.analyst_cli --role analyst "$1" > $D/out_$n.txt 2>&1
cat $D/out_$n.txt; echo "[rev2 call $n]"
