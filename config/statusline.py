#!/usr/bin/env python3

import json
import os
import subprocess
import sys
import time
from datetime import datetime


RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"

GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"
BLUE = "\033[34m"
MAGENTA = "\033[35m"


def git(args, cwd):
    try:
        return subprocess.check_output(
            ["git", *args],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=0.25,
        ).strip()
    except Exception:
        return ""


def pct_color(value):
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return DIM

    if pct >= 85:
        return RED
    if pct >= 65:
        return YELLOW
    return GREEN


def bar(value, width=10):
    try:
        pct = max(0.0, min(100.0, float(value)))
    except (TypeError, ValueError):
        pct = 0

    filled = round(pct / 100 * width)
    return "█" * filled + "░" * (width - filled)


def fmt_pct(value):
    try:
        return f"{float(value):.0f}%"
    except (TypeError, ValueError):
        return "?"


def fmt_tokens(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return "?"

    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}m"
    if value >= 1_000:
        return f"{value / 1_000:.0f}k"
    return str(value)


def fmt_context_capacity(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return ""

    if value >= 1_000_000:
        return f"{value / 1_000_000:g}M"
    if value >= 1_000:
        return f"{value // 1_000}K"
    return str(value)


def fmt_reset(epoch, weekly=False):
    """Time remaining until the limit resets, always as a countdown."""
    if not epoch:
        return "?"

    try:
        remaining = int(float(epoch) - time.time())
    except Exception:
        return "?"

    if remaining <= 0:
        return "now"

    days, rem = divmod(remaining, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60

    if days:
        return f"{days}d{hours:02d}h"
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m"


def discover_limits(obj, path=()):
    found = []

    if not isinstance(obj, dict):
        return found

    if "used_percentage" in obj:
        found.append(
            (
                path,
                obj.get("used_percentage"),
                obj.get("resets_at"),
            )
        )

    for key, value in obj.items():
        if isinstance(value, dict):
            found.extend(discover_limits(value, path + (key,)))

    return found


def limit_label(path):
    joined = ".".join(path).lower()

    if "fable" in joined:
        return "F5"

    if "five_hour" in joined:
        return "5H"

    if "seven_day" in joined:
        return "7D"

    raw = path[-1] if path else "LIMIT"
    return raw.upper().replace("_", "-")


def limit_priority(item):
    path = ".".join(item[0]).lower()

    if "five_hour" in path:
        return (0, path)

    if "seven_day" in path and "fable" not in path:
        return (1, path)

    if "fable" in path:
        return (2, path)

    return (10, path)


data = json.load(sys.stdin)

# Persist account rate limits so agents can read them (~/.claude/rate-limits.json).
try:
    if data.get("rate_limits"):
        _rl_path = os.path.expanduser("~/.claude/rate-limits.json")
        try:
            with open(_rl_path) as _rl_old_file:
                _rl_old = json.load(_rl_old_file).get("rate_limits") or {}
        except Exception:
            _rl_old = {}
        _rl_new = {}
        for _kind, _limit in data["rate_limits"].items():
            _old = _rl_old.get(_kind)
            # Usage never falls within one window, so a lower reading for the same reset is an older one.
            if (isinstance(_limit, dict) and isinstance(_old, dict)
                    and _old.get("resets_at") == _limit.get("resets_at")
                    and isinstance(_old.get("used_percentage"), (int, float))
                    and isinstance(_limit.get("used_percentage"), (int, float))
                    and _old["used_percentage"] > _limit["used_percentage"]):
                _limit = {**_limit, "used_percentage": _old["used_percentage"]}
            _rl_new[_kind] = _limit
        _rl_tmp = f"{_rl_path}.{os.getpid()}.tmp"
        with open(_rl_tmp, "w") as _rl_file:
            json.dump({"captured_at": int(time.time()), "session_id": data.get("session_id"),
                       "rate_limits": _rl_new}, _rl_file)
        os.replace(_rl_tmp, _rl_path)
except Exception:
    pass

cwd = (
    data.get("workspace", {}).get("current_dir")
    or data.get("cwd")
    or os.getcwd()
)

if os.getenv("CLAUDE_STATUSLINE_DEBUG"):
    try:
        with open("/tmp/claude-statusline.json", "w") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


# =====================================================================
# LINE 1
# Model + context capacity + reasoning + Git
# =====================================================================

line1 = []


# Model
model = data.get("model") or {}
model_name = model.get("display_name") or model.get("id") or "Claude"

ctx = data.get("context_window") or {}
window_size = ctx.get("context_window_size")
capacity = fmt_context_capacity(window_size)

model_text = model_name
if capacity:
    model_text += f" {capacity}"

line1.append(
    f"{BOLD}{CYAN}{model_text}{RESET}"
)


# Effort / thinking
effort = data.get("effort") or {}
effort_level = effort.get("level")

thinking = data.get("thinking") or {}
thinking_enabled = thinking.get("enabled")

reasoning_parts = []

if effort_level:
    reasoning_parts.append(str(effort_level).upper())

if thinking_enabled is True:
    reasoning_parts.append("THINK")

if reasoning_parts:
    line1.append(
        f"{MAGENTA}{' · '.join(reasoning_parts)}{RESET}"
    )


# Repo
repo_root = git(
    ["rev-parse", "--show-toplevel"],
    cwd,
)

repo_name = (
    os.path.basename(repo_root)
    if repo_root
    else os.path.basename(cwd)
)

line1.append(
    f"{CYAN}{repo_name}{RESET}"
)


# Branch
branch = git(
    ["branch", "--show-current"],
    cwd,
)

if not branch:
    branch = (
        (data.get("worktree") or {}).get("branch")
        or ""
    )

if branch:
    line1.append(
        f"{BLUE} {branch}{RESET}"
    )


# HEAD
sha = git(
    ["rev-parse", "--short=7", "HEAD"],
    cwd,
)

if sha:
    line1.append(
        f"{DIM}@{sha}{RESET}"
    )


# Upstream
upstream = git(
    ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
    cwd,
)

if upstream:
    line1.append(
        f"{DIM}→{upstream}{RESET}"
    )


# Ahead / behind
ahead = 0
behind = 0

counts = git(
    [
        "rev-list",
        "--left-right",
        "--count",
        "@{upstream}...HEAD",
    ],
    cwd,
)

if counts:
    try:
        behind, ahead = map(int, counts.split())
    except ValueError:
        pass

sync_parts = []

if ahead:
    sync_parts.append(
        f"{GREEN}↑{ahead}{RESET}"
    )

if behind:
    sync_parts.append(
        f"{RED}↓{behind}{RESET}"
    )

if counts and not ahead and not behind:
    sync_parts.append(
        f"{DIM}↑0 ↓0{RESET}"
    )

if sync_parts:
    line1.append(
        " ".join(sync_parts)
    )


# Working tree
porcelain = git(
    ["status", "--porcelain"],
    cwd,
)

staged = 0
modified = 0
untracked = 0
conflicts = 0

if porcelain:
    for row in porcelain.splitlines():

        if row.startswith("??"):
            untracked += 1
            continue

        if len(row) < 2:
            continue

        x = row[0]
        y = row[1]

        if (
            x == "U"
            or y == "U"
            or (x == "A" and y == "A")
            or (x == "D" and y == "D")
        ):
            conflicts += 1
            continue

        if x != " ":
            staged += 1

        if y != " ":
            modified += 1


working_parts = []

if staged:
    working_parts.append(
        f"{GREEN}+{staged}{RESET}"
    )

if modified:
    working_parts.append(
        f"{YELLOW}~{modified}{RESET}"
    )

if untracked:
    working_parts.append(
        f"{YELLOW}?{untracked}{RESET}"
    )

if conflicts:
    working_parts.append(
        f"{RED}!{conflicts}{RESET}"
    )

if working_parts:
    line1.append(
        " ".join(working_parts)
    )
else:
    line1.append(
        f"{DIM}clean{RESET}"
    )


# Worktree
worktree = data.get("worktree") or {}
worktree_name = worktree.get("name")

legacy_worktree = (
    (data.get("workspace") or {}).get("git_worktree")
)

if worktree_name:
    line1.append(
        f"{DIM}WT:{worktree_name}{RESET}"
    )
elif legacy_worktree:
    line1.append(
        f"{DIM}WT:{legacy_worktree}{RESET}"
    )


print(" │ ".join(line1))


# =====================================================================
# LINE 2
# Context usage + cost + ALL rate limits
# =====================================================================

line2 = []


# Context Budget
#
# The model capacity is shown on line 1 (for example Opus 1M).
# The bar tracks the live window unless an explicit budget is set in
# CLAUDE_CODE_AUTO_COMPACT_WINDOW.

ctx_pct = ctx.get("used_percentage")

used_tokens = None

# Use Claude Code's own context percentage as the source of truth,
# then translate it from the full model window into token count.
if ctx_pct is not None and window_size:
    try:
        used_tokens = int(
            float(ctx_pct) / 100.0 * int(window_size)
        )
    except (TypeError, ValueError):
        used_tokens = None


auto_window_raw = os.getenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW")

try:
    auto_window = int(auto_window_raw) if auto_window_raw else 0
except (TypeError, ValueError):
    auto_window = 0

explicit_budget = auto_window > 0

if not explicit_budget:
    try:
        auto_window = int(window_size or 0)
    except (TypeError, ValueError):
        auto_window = 0


if used_tokens is not None and auto_window > 0:
    budget_pct = min(
        100.0,
        used_tokens / auto_window * 100.0,
    )

    remaining = max(
        0,
        auto_window - used_tokens,
    )

    color = pct_color(budget_pct)

    context_text = (
        f"Context Budget "
        f"{bar(budget_pct)} "
        f"{budget_pct:.0f}% "
        f"· {fmt_tokens(used_tokens)}"
        f"/{fmt_tokens(auto_window)} "
        f"{'BUDGET' if explicit_budget else 'AUTO'} "
        f"· {fmt_tokens(remaining)} left"
    )

    line2.append(
        f"{color}{context_text}{RESET}"
    )

elif ctx_pct is not None:
    color = pct_color(ctx_pct)

    line2.append(
        f"{color}"
        f"Context {bar(ctx_pct)} {fmt_pct(ctx_pct)}"
        f"{RESET}"
    )


# Cost
cost = data.get("cost") or {}
total_cost = cost.get("total_cost_usd")

if total_cost is not None:
    line2.append(
        f"{MAGENTA}"
        f"COST ${float(total_cost):.2f}"
        f"{RESET}"
    )


# Limits
rate_limits = data.get("rate_limits") or {}

limits = discover_limits(rate_limits)
limits.sort(key=limit_priority)

seen = set()

for path, used, reset_at in limits:

    if used is None:
        continue

    label = limit_label(path)

    if label in seen:
        continue

    seen.add(label)

    path_text = ".".join(path).lower()

    weekly = (
        "seven_day" in path_text
        or "week" in path_text
        or "fable" in path_text
    )

    color = pct_color(used)

    text = (
        f"{label} "
        f"{bar(used)} "
        f"{fmt_pct(used)} "
        f"↻{fmt_reset(reset_at, weekly=weekly)}"
    )

    line2.append(
        f"{color}{text}{RESET}"
    )


if not limits:
    line2.append(
        f"{DIM}LIMITS waiting…{RESET}"
    )


print(" │ ".join(line2))


# =====================================================================
# CODEX
# One short line while this session has a Codex run in setup or running.
# =====================================================================

def codex_active_count(session_id):
    if not session_id:
        return 0
    probe = subprocess.run(
        ["pgrep", "-f", r"codex exec --json|(local|mobile)-impl\.sh|(codex-local|local-agents-run)\.py run"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=0.5,
    )
    if probe.returncode != 0:
        return 0
    out = subprocess.run(
        ["/usr/bin/python3", os.path.expanduser("~/.claude/tools/local-agents-run.py"),
         "status", "--json", "--active-only", "--session", str(session_id)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=1.5,
    )
    if out.returncode != 0:
        return 0
    runs = json.loads(out.stdout).get("runs") or []
    return len([r for r in runs if r.get("state") in ("setup", "running")])


try:
    codex_count = codex_active_count(data.get("session_id"))
    if codex_count:
        print(f"{CYAN}Codex {codex_count} running{RESET}{DIM} · /codex{RESET}")
except Exception:
    pass
