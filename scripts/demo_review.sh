#!/usr/bin/env bash
# End-to-end approval-gate demo with the replay provider and real Docker test runs.
# No API key is used. Checks that export is refused before approval and with a
# wrong fingerprint, succeeds after approval, and never touches the original repo.
set -euo pipefail

repo="tests/fixtures/sample_repo"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

expect_refusal() {
  if "$@" >"$work/out.txt" 2>&1; then
    cat "$work/out.txt"; echo "FAIL: expected a refusal: $*" >&2; exit 1
  fi
  grep -q "refused" "$work/out.txt" || { cat "$work/out.txt"; exit 1; }
  echo "ok (refused): ${*:4:2}"
}

uv run patchpilot agent run --repo "$repo" --issue-file "$repo/ISSUE.md" \
  --script configs/replay/agent_demo.json --task-id review-demo \
  --save-dir "$work/runs" | tee "$work/run.txt"
run_dir="$(sed -n 's/^saved for review: //p' "$work/run.txt")"
fingerprint="$(uv run patchpilot review show "$run_dir" | sed -n 's/^fingerprint (sha256): //p')"
echo "run: $run_dir"
echo "fingerprint: $fingerprint"

expect_refusal uv run patchpilot review export "$run_dir" --out "$work/early.patch"
expect_refusal uv run patchpilot review approve "$run_dir" \
  --fingerprint "$(printf '0%.0s' {1..64})" --reviewer demo
uv run patchpilot review approve "$run_dir" --fingerprint "$fingerprint" --reviewer demo
expect_refusal uv run patchpilot review export "$run_dir" --out "$repo/fix.patch"
uv run patchpilot review export "$run_dir" --out "$work/fix.patch"
cmp "$work/fix.patch" "$run_dir/patch.diff"
expect_refusal uv run patchpilot review export "$run_dir" --out "$work/fix.patch"
git diff --exit-code -- "$repo"
test -z "$(git status --porcelain -- "$repo")"
echo "approval-gate demo passed"
