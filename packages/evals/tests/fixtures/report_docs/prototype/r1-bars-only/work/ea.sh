#!/bin/bash
# usage: ea.sh '<json without snapshot_id>'  -- adds snapshot_id, logs each call
W=/opt/3tears/.claude/wt/rk-w2-proto/packages/evals/tests/fixtures/report_docs/prototype/r1-bars-only/work
SID="report-snapshot:0d5f1d10bda1a44e6a0a2c413ea25524"
for arg in "$@"; do
  J=$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); d.get("action")!="help" and d.setdefault("snapshot_id",sys.argv[2]); print(json.dumps(d))' "$arg" "$SID")
  echo "$J" >> $W/calls.log
  echo "=================== $J"
  (cd /opt/3tears/.claude/wt/rk-analyst && uv run python -m packages.evals.tests.fixtures.report_plans.analyst_cli --role analyst "$J")
done
