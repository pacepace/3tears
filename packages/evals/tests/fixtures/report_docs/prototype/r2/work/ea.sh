#!/bin/bash
# usage: ea.sh '<json>'  -- calls evals_analyst, logs call and output
W=/opt/3tears/.claude/wt/rk-w2-proto/packages/evals/tests/fixtures/report_docs/prototype/r2/work
n=$(( $(cat $W/count 2>/dev/null || echo 0) + 1 )); echo $n > $W/count
cd /opt/3tears/.claude/wt/rk-analyst
out=$(uv run python -m packages.evals.tests.fixtures.report_plans.analyst_cli --role analyst "$1" 2>&1)
printf '=== call %s\n%s\n---\n%s\n' "$n" "$1" "$out" >> $W/calls.log
echo "$out"
