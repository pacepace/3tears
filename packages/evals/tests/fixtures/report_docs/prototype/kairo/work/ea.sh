#!/bin/bash
# usage: ea.sh '<json without snapshot_id>'  -- logs each call
S=report-snapshot:3ff885d1a8a1fc93b10a92a4466aa48a
LOG=/opt/3tears/.claude/wt/rk-w2-proto/packages/evals/tests/fixtures/report_docs/prototype/kairo/work/calls-r1.log
J=$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); d.setdefault("snapshot_id",sys.argv[2]) if d.get("action")!="help" else None; print(json.dumps(d))' "$1" "$S")
echo "$J" >> $LOG
cd /opt/3tears/.claude/wt/rk-analyst && uv run python -m packages.evals.tests.fixtures.report_plans.analyst_cli --role analyst "$J" 2>&1
