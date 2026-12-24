#!/bin/sh
set -eu
mkdir -p /logs/verifier
# A no-result trial intentionally emits no numeric reward.
rm -f /logs/verifier/reward.txt /logs/verifier/reward.json
python /tests/grade.py /app/evidence/run.json --output /logs/verifier/grade.json --reward-dir /logs/verifier
