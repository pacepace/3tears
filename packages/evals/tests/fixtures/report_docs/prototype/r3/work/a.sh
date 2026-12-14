#!/usr/bin/env bash
# usage: a.sh '<json without snapshot_id>'  -> runs evals_analyst with the r3 snapshot id, logs the call
W=/opt/3tears/.claude/wt/rk-w2-proto/packages/evals/tests/fixtures/report_docs/prototype/r3/work
J=$(python3 -I -c 'import json,sys; d=json.loads(sys.argv[1]); d.get("action")!="help" and d.setdefault("snapshot_id","report-snapshot:780eb5ac76107dd14521e9e7268f064c"); print(json.dumps(d))' "$1")
echo "$J" >> $W/calls.log
cd /opt/3tears/.claude/wt/rk-analyst && uv run python -m packages.evals.tests.fixtures.report_plans.analyst_cli --role analyst "$J" 2>&1
