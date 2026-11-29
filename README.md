# claude-code-setup

My personal Claude Code setup, published as-is. Nothing here is turnkey: paths, repo names and several hooks reflect my own workflow. Project, account and repository names are generic placeholders (`your-account`, `your-repo`, `project-a`, `project-b`); adjust them before use.

## Contents

| Path | What it is |
| --- | --- |
| `plugins/espresso-clawd` | Theme plugin: warm espresso colors and an animated Clawd backdrop behind the chat |
| `plugins/glass-panel` | Row above the prompt box: folder, model, context, cost |
| `plugins/codex-runs` | Pane and status line for local Codex runs and recent Codex threads |
| `plugins/.claude-plugin/marketplace.json` | Local marketplace listing the three plugins |
| `hooks/` | PreToolUse / Stop guards (git stash block, gh body guard, reply-language guards, record-file guard, remote-review and pre-tag gates) with tests |
| `tools/codex-local.py` | Dispatches a task to Codex on this Mac or an SSH node; stall watch, sandbox deny list, tests |
| `skills/codex-local` | Skill describing when and how to use `codex-local.py` |
| `config/` | `statusline.py`, `statusline-command.sh`, and `settings.example.json` (theme, status line, hooks, plugin enablement) |

## Install

```bash
mkdir -p ~/.claude/local-plugins && cp -R plugins/. ~/.claude/local-plugins/
cp hooks/*.py ~/.claude/hooks/
cp tools/*.py tools/codex-sandbox-deny.txt ~/.claude/tools/
cp config/statusline.py ~/.claude/
```

Then merge the relevant parts of `config/settings.example.json` into `~/.claude/settings.json`. Hook commands there assume `/usr/bin/python3` and `~/.claude/...`.

## Not included

- `~/.claude/settings.json` itself, memory, history, session data and credentials.
- `codex-local.hosts.json` and `codex-local.repos.json` (node hostnames, proxies and local repo paths). `codex-local.py` reads them from `~/.claude/tools/`; create your own.
- Hooks and tools bound to private services (board dispatch, coordinator reconcile, records store).
- The tool tests under `tools/` load the omitted registry files and fail without them; `hooks/tests` runs standalone.
- The generated `.claude-plugin/types/claude-code*` type files; regenerate them with Claude Code's plugin tooling.

## License

MIT
