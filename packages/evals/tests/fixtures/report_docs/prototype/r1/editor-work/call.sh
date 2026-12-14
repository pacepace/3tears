#!/bin/bash
# usage: call.sh '<json>'
LOG=/opt/3tears/.claude/wt/rk-w2-proto/packages/evals/tests/fixtures/report_docs/prototype/r1/editor-work/calls.log
echo "$1" >> "$LOG"
cd /opt/3tears/.claude/wt/rk-analyst && uv run python -m packages.evals.tests.fixtures.report_plans.analyst_cli --role editor "$1" 2>&1
