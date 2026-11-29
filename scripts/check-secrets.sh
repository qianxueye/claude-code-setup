#!/bin/sh
# /Users/node is the fake home used by test fixtures. Scan tracked and staged files for keys, tokens, private keys, local paths and private hosts. Exit 1 on any hit.
cd "$(git rev-parse --show-toplevel)" || exit 2
PATTERN='(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_|sk-[A-Za-z0-9_-]{20,}|sk-ant-|AKIA[0-9A-Z]{16}|xox[baprs]-|AIza[0-9A-Za-z_-]{30,}|BEGIN [A-Z ]*PRIVATE KEY|eyJ[A-Za-z0-9_-]{20,}\.|(api[_-]?key|secret|token|passw(or)?d|passphrase)["'"'"' ]*[:=]["'"'"' ]*[A-Za-z0-9/+_-]{12,}|/Users/[a-z]|\b(10|192\.168|172\.(1[6-9]|2[0-9]|3[01]))\.[0-9]+\.[0-9]+(\.[0-9]+)?\b)'
if git grep -nIE "$PATTERN" -- . ':!scripts/check-secrets.sh' | grep -v "/Users/node"; then
  echo "check-secrets: remove the lines above before committing" >&2
  exit 1
fi
git ls-files | grep -iE '(^|/)(\.env[^/]*|.*\.(pem|key|p12)|id_[a-z0-9]+|credentials[^/]*|.*hosts\.json|.*repos\.json)$' && { echo "check-secrets: sensitive file name tracked" >&2; exit 1; }
echo "check-secrets: clean"
