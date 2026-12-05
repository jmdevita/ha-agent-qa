#!/usr/bin/env bash
# Set up the GitHub side of ha-agent-qa CI in an integration's repo:
# the "agent-qa" Environment (required reviewer, default branch only) and its
# secrets and variable. Safe to run again: it updates what is already there.
#
#   docs/ci/setup-repo.sh OWNER/REPO [REVIEWER]
#
# REVIEWER defaults to you (the gh login). Needs gh, logged in as a repo admin.
# Secrets are read without echoing; press Enter at a prompt to keep the
# current value.
#
# The Actions policy that allows pull_request_target has no API: import
# docs/ci/agent-qa-actions-policy.json in the repo's Settings > Actions >
# Policies > New policy > Import a ruleset. The script reminds you at the end.
set -euo pipefail

repo=${1:?usage: setup-repo.sh OWNER/REPO [REVIEWER]}
reviewer=${2:-$(gh api user -q .login)}
env=agent-qa

reviewer_id=$(gh api "users/$reviewer" -q .id)
branch=$(gh repo view "$repo" --json defaultBranchRef -q .defaultBranchRef.name)

echo "Environment '$env' in $repo: reviewer $reviewer, deployments from '$branch' only"
gh api -X PUT "repos/$repo/environments/$env" --silent --input - <<EOF
{
  "reviewers": [{"type": "User", "id": $reviewer_id}],
  "prevent_self_review": false,
  "deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}
}
EOF

existing=$(gh api "repos/$repo/environments/$env/deployment-branch-policies" \
  -q "[.branch_policies[] | select(.type == \"branch\" and .name == \"$branch\")] | length")
if [ "$existing" = "0" ]; then
  gh api -X POST "repos/$repo/environments/$env/deployment-branch-policies" --silent \
    -f name="$branch" -f type=branch
fi

for name in AGENT_BASE_URL AGENT_API_KEY; do
  if [ "$name" = AGENT_BASE_URL ]; then
    hint="the model's OpenAI-compatible URL, ending in /v1"
  else
    hint="the key only, without 'Bearer '"
  fi
  read -r -s -p "$name ($hint), Enter to keep: " value
  echo
  if [ -n "$value" ]; then
    printf '%s' "$value" | gh secret set "$name" --env "$env" --repo "$repo"
  fi
  unset value
done

read -r -p "AGENT_MODEL (model name), Enter to keep: " model
if [ -n "$model" ]; then
  gh variable set AGENT_MODEL --env "$env" --repo "$repo" --body "$model"
fi

echo
echo "Done. Still to do by hand, once per repo:"
echo "  https://github.com/$repo/settings/actions/policies > New policy > Import a ruleset"
echo "  and choose docs/ci/agent-qa-actions-policy.json from ha-agent-qa."
