#!/usr/bin/env bash
set -euo pipefail

JOB_NAME="scholar-pipeline-daily"
CRON_EXPR="${1:-0 9 * * *}"
TZ_NAME="${TZ_NAME:-Asia/Tokyo}"
MESSAGE=$(cat <<'EOF'
Run the scholar mail pipeline once.

Steps:
1. Use exec in the repository root.
2. Run exactly: ./run.sh run-once
3. If there are new Scholar alert emails, let the pipeline process them normally.
4. If there is no new mail, stay quiet.
5. If Gmail auth is expired/revoked or another blocking error happens, report a short failure summary.
6. Do not post extra chat messages on success; the pipeline itself handles Slack posting.
EOF
)

existing_id=$(openclaw cron list --json | python3 -c 'import json,sys
jobs=json.load(sys.stdin).get("jobs", [])
for job in jobs:
    if job.get("name") == "scholar-pipeline-daily":
        print(job.get("jobId") or job.get("id") or "")
        break')

if [[ -n "${existing_id}" ]]; then
  openclaw cron edit "$existing_id" \
    --name "$JOB_NAME" \
    --cron "$CRON_EXPR" \
    --tz "$TZ_NAME" \
    --session isolated \
    --message "$MESSAGE" \
    --no-deliver
  echo "Updated cron job: $existing_id"
else
  openclaw cron add \
    --name "$JOB_NAME" \
    --cron "$CRON_EXPR" \
    --tz "$TZ_NAME" \
    --session isolated \
    --message "$MESSAGE" \
    --no-deliver
fi
