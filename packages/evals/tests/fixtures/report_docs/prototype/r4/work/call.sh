#!/bin/bash
D=/tmp/claude-1000/-opt-3tears/2460cb6f-0bff-4e3b-a2dc-3ca999173d51/scratchpad/analyst-r4-c78a
n=$(( $(cat $D/count) + 1 )); echo $n > $D/count
printf '%s\n' "$1" > $D/call_$n.json
cd /opt/3tears/.claude/wt/rk-analyst && uv run python -m packages.evals.tests.fixtures.report_plans.analyst_cli --role analyst "$1" > $D/out_$n.txt 2>&1
cat $D/out_$n.txt; echo "[call $n]"
