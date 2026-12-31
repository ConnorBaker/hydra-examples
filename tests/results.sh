# shellcheck shell=bash
set -euo pipefail
plan='[{"test_abstract":{"plan.tftest.hcl":["one"]}},
  {"test_run":{"path":"plan.tftest.hcl","run":"one","status":"pass"}},
  {"test_summary":{"status":"pass","passed":1,"failed":0,"errored":0,"skipped":0}}]'
verify() { jq -ce --argjson suites '["plan.tftest.hcl"]' -f "$1" >/dev/null; }
verify "$1" <<< "$plan"
for change in '[]' 'del(.[0])' 'del(.[1])' '. + [.[1]]' 'del(.[2])' '.[1].test_run.status="skip"' \
    '.[1].test_run.run="other"' '.[2].test_summary.skipped=1' \
    'del(.[1]) | .[0].test_abstract["plan.tftest.hcl"]=[] | .[1].test_summary.passed=0'; do
  bad=$(jq -c "$change" <<< "$plan")
  if verify "$1" <<< "$bad" 2>/dev/null; then echo "Unexpected success: $change" >&2; exit 1; fi
done
