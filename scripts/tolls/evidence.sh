#!/bin/sh
# Toll evidence (audit/, pricing-candidates/) lives on the `tolls-evidence`
# branch, because jsDelivr refuses to serve `main` to the app over 50 MB.
#
#   scripts/tolls/evidence.sh fetch        put both folders in this checkout (git-ignored)
#   scripts/tolls/evidence.sh save NAME    commit them on branch NAME-evidence, based on tolls-evidence
#
# `fetch` never overwrites existing folders. `save` neither pushes nor merges.
set -eu
cd "$(dirname "$0")/../.."
BRANCH=tolls-evidence
STAMP=pricing-candidates/.evidence-base

case ${1:-} in
fetch)
  for d in audit pricing-candidates; do
    [ ! -e "$d" ] || { echo "$d/ already exists; save your changes and remove it to fetch again" >&2; exit 1; }
  done
  git fetch -q origin "$BRANCH"
  base=$(git rev-parse FETCH_HEAD)
  tmp=$(mktemp)
  trap 'rm -f "$tmp"' EXIT
  git archive -o "$tmp" "$base" audit pricing-candidates
  tar -xf "$tmp"
  echo "$base" > "$STAMP"
  echo "Toll evidence ready (${base})."
  ;;
save)
  name=${2:?usage: scripts/tolls/evidence.sh save NAME}
  for d in audit pricing-candidates; do
    [ -d "$d" ] || { echo "$d/ is missing; run fetch first" >&2; exit 1; }
  done
  # Start from the version that was fetched, so newer evidence merged meanwhile
  # shows up as a merge conflict instead of being silently reverted.
  base=$(cat "$STAMP")
  tree=.claude/worktrees/evidence-$(echo "$name" | tr '/' '-')
  git worktree add -q -b "$name-evidence" "$tree" "$base"
  rm -rf "$tree/audit" "$tree/pricing-candidates"
  cp -R audit pricing-candidates "$tree/"
  rm -f "$tree/$STAMP"
  git -C "$tree" add -A audit pricing-candidates
  if git -C "$tree" diff --cached --quiet; then
    echo "No evidence changes to save."
    git worktree remove --force "$tree"
    git branch -D "$name-evidence" >/dev/null
    exit 0
  fi
  git -C "$tree" commit -q -m "Toll evidence: $name"
  git -C "$tree" show --stat --format=%h HEAD | tail -1
  git worktree remove --force "$tree"
  echo "Now: git push -u origin $name-evidence, and open its PR into $BRANCH (never into main)."
  ;;
*) sed -n '2,8p' "$0"; exit 2 ;;
esac
