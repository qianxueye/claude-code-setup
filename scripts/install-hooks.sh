#!/bin/sh
# Point this clone at the tracked hooks so every commit runs the secret check.
cd "$(git rev-parse --show-toplevel)" || exit 2
git config core.hooksPath .githooks && echo "pre-commit hook enabled"
