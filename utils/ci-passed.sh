#!/usr/bin/env bash
# List ci_passed notifications from the hermes-notify outbox for one KST date,
# with the PR's /run comment that started each run (e.g. "/run all" vs "/run rerun <id>").
# Usage: utils/ci-passed.sh [YYYY-MM-DD]   (default: today in KST)
set -euo pipefail

day=${1:-$(TZ=Asia/Seoul date +%F)}
repo=CUBRID/cubrid
db="${XDG_STATE_HOME:-$HOME/.local/state}/hermes-notify/notify.sqlite3"
from=$(date -u -d "$day 00:00 +0900" +%FT%TZ)
to=$(date -u -d "$day 00:00 +0900 + 1 day" +%FT%TZ)

rows=$(sqlite3 -separator ' ' "$db" "
    select created_at, pr_number, json_extract(payload_json, '$.run_url')
      from notifications
     where kind = 'ci_passed' and created_at >= '$from' and created_at < '$to'
     order by id")
if [ -z "$rows" ]; then
    echo "no ci_passed notifications on $day (KST)"
    exit 0
fi

while read -r sent pr url; do
    run_id=${url##*/}
    started=$(gh run view "$run_id" -R "$repo" --json createdAt --jq .createdAt 2>/dev/null || true)
    trigger=$(gh api "repos/$repo/issues/$pr/comments" --paginate \
        --jq ".[] | select(.created_at <= \"$started\" and (.body | startswith(\"/run\"))) | .body" \
        2>/dev/null | tail -1)
    printf 'PR #%-5s  sent %s  trigger: %-24s  %s\n' "$pr" "$sent" "${trigger:-?}" "$url"
done <<< "$rows"
