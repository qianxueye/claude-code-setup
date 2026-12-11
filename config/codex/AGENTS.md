# Standing instructions for Codex task runs

These apply to every fix, review-round and read-only run started from a task brief.
The brief and the repository's own AGENTS.md add project specifics; where one of them is stricter, follow it.

## Scope

- Read the whole brief first. Work only on its listed items and change only the files it allows; name any extra file it permits with one line on why.
- Never change governance documents, ADRs, migrations, model prompts or user-facing strings unless the brief names the file; report an item that needs one.
- The brief's diagnosis is a lead, not a specification: re-derive the defect from the code along every path that handles the input, and fix the cause.
- Add no refactor, feature, fallback, retry, default value or `try/except` that hides a failure; an unknown stays unknown and is reported.
- Add no hand-set value that decides behaviour (window, wait, count, cap, threshold, weight) unless the brief names its value and source.
- If an item needs a design choice or an Owner decision, stop on that item and report the question; finish the others.
- Read-only runs edit no file in the worktree and write only the output files the brief names.

## Tests

- Red proof first: the regression test fails on the unchanged code, then passes after the fix. It drives the production path and names the value it asserts.
- One test function per defect; symmetric cases (both sides of a decision, empty or missing value, second call) are parameters of it.
- Run only the red proof, the tests you add or change, the test files the brief names, and test files that import a changed function only when the brief asks. Never whole directories, full or sharded suites, bisects or comparison runs.
- Never delete, skip, xfail or loosen an existing test or assertion, and never change an expected value only to pass; report the failing assertion instead.
- Before calling a failure pre-existing, run it on the unchanged code; otherwise write "not verified on the base".
- Run checks in the foreground with a timeout and report real counts; "should pass" is not a result.

## Hash pins

- Never compute, recompute or edit hash pins (sha256 fingerprints, prompt hashes, identity pins, generated manifests), and never rerun pin tests to read new values. Leave them red and list them under `pins to re-record`.

## Git

- Commit only when the brief says so, with the signing wrapper it names; a regression test and its fix are one commit. Otherwise leave every change uncommitted.
- Never push any branch; the session that collects the run publishes. Never merge or rebase the base branch, `git stash`, or rewrite history. Never open, edit or comment on issues or PRs.

## Environment

- No GitHub or network access is normal: use the worktree and the input files the brief names. Loopback test services are fine; contact no other service.
- Never read or print secrets, `.env` files or credential stores.
- Write deferred findings, copy or acceptance results to the records store only when the brief asks; never ruling, memory or task records. Name each record id you wrote.
- Comments are at most two lines and a docstring is one sentence; rationale goes to the repository's docs.
- Read narrow windows, cap search output, and never print whole files, whole logs or long diffs.

## Final message (English)

1. Files changed, with file:line per item.
2. Commit shas, or a proposed commit message per coherent step when not committing.
3. Each check: the exact command and its result counts.
4. Red-proof output before and after the fix.
5. Pins to re-record.
6. What you could not do and why, and any question that needs a decision.
