#!/bin/bash
# Periodic cleanup of ended executor run dirs on build nodes (~/codex-work/codex-local-runs), older than KEEP_DAYS.
# Protects every live run (local-agents-run and rdispatch status) and every uncollected run in the watch report;
# node-check worktrees are left to node-check's own locked prune_wt. Removed names go to ssd-sweep.log.
set -u
KEEP_DAYS="${SSD_SWEEP_KEEP_DAYS:-2}"   # plain configuration
NODES="${SSD_SWEEP_NODES:-}"   # plain configuration: space-separated ssh host names of the build nodes
[ -n "$NODES" ] || { echo "ssd-sweep: set SSD_SWEEP_NODES" >&2; exit 2; }
TOOLS="$HOME/.claude/tools"
LOG="$TOOLS/ssd-sweep.log"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=12 -o ServerAliveInterval=5 -o ServerAliveCountMax=2)
ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }

las=$(/usr/bin/python3 "$TOOLS/local-agents-run.py" status 2>/dev/null) || { echo "$(ts) skipped: local-agents-run status unreadable" >> "$LOG"; exit 0; }
rds=$(/usr/bin/python3 "$TOOLS/rdispatch.py" status 2>/dev/null) || { echo "$(ts) skipped: rdispatch status unreadable" >> "$LOG"; exit 0; }
unc=$(/usr/bin/python3 -c 'import json,sys; r=json.load(open(sys.argv[1])); print("\n".join(str(u.get("task") or u.get("run") or u) if isinstance(u,dict) else str(u) for u in r.get("uncollected") or []))' "$TOOLS/stale-work-watch.report.json" 2>/dev/null) || { echo "$(ts) skipped: watch report unreadable" >> "$LOG"; exit 0; }
# Prefixes of protected run dirs: live local-agents runs, live rdispatch runs (task name and rd-<id>), uncollected runs.
protect=$( { printf '%s\n' "$las" | awk '$1=="running"||$1=="setup"{n=$2; sub(/^[^\/]*\//,"",n); print n}';
             printf '%s\n' "$rds" | awk '$2!="done"&&$2!="failed"&&$2!="aborted"&&$2!="acked"{id=$1; sub(/^d/,"",id); print "rd-" id; for(i=3;i<=NF;i++) if($i ~ /^task=/){t=$i; sub(/^task=/,"",t); print t}}';
             printf '%s\n' "$unc"; } | grep -v '^$' | sort -u)

for n in $NODES; do
  before=$("${SSH[@]}" "$n" 'df -Pk "$HOME" | tail -1 | awk "{print \$4}"' 2>/dev/null)
  old=$("${SSH[@]}" "$n" "cd ~/codex-work/codex-local-runs 2>/dev/null && find . -mindepth 1 -maxdepth 1 -type d -mtime +$KEEP_DAYS | sed 's|^\./||'" 2>/dev/null)
  doomed=()
  for d in $old; do
    keep=0
    while IFS= read -r p; do [ -n "$p" ] && case "$d" in "$p"|"$p"-*) keep=1; break;; esac; done <<< "$protect"
    [ $keep -eq 0 ] && doomed+=("$d")
  done
  if [ ${#doomed[@]} -gt 0 ]; then
    printf '%s\n' "${doomed[@]}" | "${SSH[@]}" "$n" 'cd ~/codex-work/codex-local-runs && while IFS= read -r d; do case "$d" in ""|*/*|.*) continue;; esac; rm -rf -- "$d"; done' 2>/dev/null
  fi
  after=$("${SSH[@]}" "$n" 'df -Pk "$HOME" | tail -1 | awk "{print \$4}"' 2>/dev/null)
  echo "$(ts) $n: removed ${#doomed[@]} run dirs older than ${KEEP_DAYS}d; free ${before:-?} -> ${after:-?} KiB; names: ${doomed[*]:-none}" >> "$LOG"
done
