#!/usr/bin/env bash
# merge-master.sh — bring branches up to date with master and push them.
#
#   ./merge-master.sh                     every branch on origin except master
#   ./merge-master.sh dnsmasq youtube-dl  just these branches
#   ./merge-master.sh --dry-run           show what would happen; change nothing
#
# For each branch: switch to it, fast-forward it to origin/<branch>, merge origin/master,
# push. A branch whose merge has conflicts is put back as it was (merge aborted, nothing
# pushed) and listed at the end; the rest carry on. You end up back on the branch you started on.
# Exit code: 0 all done, 1 something failed or conflicted.
set -uo pipefail

MAIN=master
REMOTE=origin
DRY=false
BRANCHES=()
for a in "$@"; do
  case "$a" in
    --dry-run|-n) DRY=true ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    -*) echo "unknown option: $a" >&2; exit 1 ;;
    *) BRANCHES+=("$a") ;;
  esac
done

cd "$(git rev-parse --show-toplevel 2>/dev/null)" || { echo "not inside a git repository" >&2; exit 1; }
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "you have uncommitted changes — commit or stash them first:" >&2
  git status --short --untracked-files=no >&2
  exit 1
fi
START=$(git symbolic-ref --quiet --short HEAD || git rev-parse HEAD)

echo "== fetching $REMOTE"
git fetch --prune "$REMOTE" || { echo "fetch failed" >&2; exit 1; }

if [ ${#BRANCHES[@]} -eq 0 ]; then
  # (no mapfile: macOS ships bash 3.2)
  while IFS= read -r b; do BRANCHES+=("$b"); done < <(git for-each-ref --format='%(refname:lstrip=3)' "refs/remotes/$REMOTE/" \
                                                     | grep -vxE "HEAD|$MAIN")
fi

done_=() uptodate=() conflicts=() failed=()
for b in ${BRANCHES[@]+"${BRANCHES[@]}"}; do
  echo
  echo "== $b"
  if ! git rev-parse --verify --quiet "refs/remotes/$REMOTE/$b" >/dev/null; then
    echo "   no such branch on $REMOTE"; failed+=("$b (not on $REMOTE)"); continue
  fi
  behind=$(git rev-list --count "$REMOTE/$b..$REMOTE/$MAIN")
  if [ "$behind" -eq 0 ]; then echo "   already has everything from $MAIN"; uptodate+=("$b"); continue; fi
  echo "   $behind commit(s) from $MAIN to merge"
  if $DRY; then
    git merge-tree --write-tree "$REMOTE/$b" "$REMOTE/$MAIN" >/dev/null 2>&1
    case $? in
      0) echo "   would merge cleanly" ;;
      1) echo "   would CONFLICT" ;;
      *) echo "   (can't pre-check conflicts: needs git 2.38+)" ;;
    esac
    continue
  fi

  # local branch = origin's copy (create it, or fast-forward it; refuse if it has unpushed work that diverged)
  if git rev-parse --verify --quiet "refs/heads/$b" >/dev/null; then
    git switch --quiet "$b" || { failed+=("$b (switch)"); continue; }
    git merge --quiet --ff-only "$REMOTE/$b" \
      || { echo "   local $b has commits not on $REMOTE — sort that out by hand"; failed+=("$b (diverged locally)"); continue; }
  else
    git switch --quiet -c "$b" --track "$REMOTE/$b" || { failed+=("$b (switch)"); continue; }
  fi

  if git merge --no-edit -m "Merge $MAIN into $b" "$REMOTE/$MAIN"; then
    if git push --quiet "$REMOTE" "$b"; then echo "   merged and pushed"; done_+=("$b")
    else echo "   push FAILED (merge is committed locally)"; failed+=("$b (push)"); fi
  else
    echo "   CONFLICT in: $(git diff --name-only --diff-filter=U | tr '\n' ' ')"
    git merge --abort
    conflicts+=("$b")
  fi
done

git switch --quiet "$START" 2>/dev/null || git checkout --quiet "$START"

echo
echo "== summary"
[ ${#done_[@]} -gt 0 ]     && echo "merged + pushed: ${done_[*]-}"
[ ${#uptodate[@]} -gt 0 ]  && echo "already up to date: ${uptodate[*]-}"
[ ${#conflicts[@]} -gt 0 ] && echo "CONFLICTS (left untouched — merge by hand): ${conflicts[*]-}"
[ ${#failed[@]} -gt 0 ]    && echo "FAILED: ${failed[*]-}"
[ ${#conflicts[@]} -eq 0 ] && [ ${#failed[@]} -eq 0 ]