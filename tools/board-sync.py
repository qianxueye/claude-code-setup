#!/usr/bin/env python3
"""Sync the project board using explicit queue links, train verdicts and dispatch activity.

Open queue marks override inferred work, subject to protected cards and advanced PR
stages. With no active link, use the existing PR, delivery and dispatch evidence.
Linked issues follow their least advanced open PR. With no open PR, review
and merge cards fall back to the last merged delivery: partial work stays
queued, and a complete delivery gets an acceptance note if there is no manual
note.
Unlinked new issues use their labels for prelaunch, deferred or record status
and otherwise go to owner review.
Use --only N,M after dispatch, --dry-run to preview, --issue-candidates to
list unlinked queue lines that mention a single open board issue, or doctor for
a read-only report of workflows, field options and status drift.
Project, field and option names come from board-sync.json (or --config / BOARD_SYNC_CONFIG);
ids are resolved by name on each run.
"""
import importlib
import json
import os
import re
import time
import subprocess
import sys
import tempfile


def _config_path():
    if __name__ == "__main__":  # an importing tool's own arguments never select this config
        import argparse
        pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
        pre.add_argument("--config")
        given = pre.parse_known_args()[0].config
        if given:
            return os.path.expanduser(given)
    return os.environ.get("BOARD_SYNC_CONFIG") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "board-sync.json")


def _load_config(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        sys.exit(f"board-sync: config {path} unreadable: {e}")


CONFIG = _load_config(_config_path())
SOURCES = CONFIG.get("sources", {})


def _path(key):
    v = SOURCES.get(key)
    return os.path.expanduser(v) if v else None


if SOURCES.get("queue_record"):  # the queue adapter modules exist only where a queue record is configured
    import train_followups
    reconcile = importlib.import_module("atc-reconcile")
else:
    train_followups = reconcile = None

OWNER, REPO = CONFIG["repo"].split("/")
STATUS = CONFIG["statuses"]
BACKLOG, RULING, BLOCKED, READY, IN_PROGRESS = (STATUS[k] for k in ("backlog", "ruling", "blocked", "ready", "in_progress"))
REVIEW, MERGE, ACCEPTANCE, DEFERRED, DONE = (STATUS[k] for k in ("review", "merge", "acceptance", "deferred", "done"))
FIELDS = CONFIG["fields"]
if FIELDS["own"] == FIELDS["note"]:
    sys.exit(f"board-sync: fields.own and fields.note both name {FIELDS['own']!r}; the owner text would overwrite notes")
PROJECT = FIELD = NOTE_FIELD = OWN_FIELD = None  # resolved by name in resolve()
FIELD_DEFS = {}
OPT = {}
DRY = "--dry-run" in sys.argv
TRAIN = os.path.join(_path("merge_queue_dir"), "tick.sh") if _path("merge_queue_dir") else None
RANK = {IN_PROGRESS: 0, READY: 0, BLOCKED: 0, REVIEW: 1, MERGE: 2, ACCEPTANCE: 3}
HUMAN_SET = {STATUS[k] for k in CONFIG["human_only"]}
BOARD_PR = {}
COORDINATOR = _path("github_request")
STATE_DIR = _path("github_state")


def _gh_cmd(endpoint, body_file=None):
    if COORDINATOR:
        cmd = [sys.executable, COORDINATOR, endpoint, "--state-dir", STATE_DIR]
        return cmd + (["--method", "POST", "--body-file", body_file] if body_file else [])
    return ["gh", "api", endpoint] + (["--input", body_file] if body_file else [])


def request(endpoint, body=None):
    """One GitHub read or write through the configured coordinator, else the gh CLI."""
    try:
        if body is None:
            out = subprocess.run(_gh_cmd(endpoint), capture_output=True, text=True, check=True, timeout=120).stdout
        else:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".json", encoding="utf-8") as f:
                json.dump(body, f)
                f.flush()
                out = subprocess.run(_gh_cmd(endpoint, f.name), capture_output=True, text=True, check=True, timeout=120).stdout
    except subprocess.CalledProcessError as e:
        print(f"coordinator {endpoint} exit {e.returncode}: {(e.stderr or '').strip()[-400:]}", file=sys.stderr)
        raise
    return json.loads(out)


def gql(query, **vars):
    result = request("graphql", {"query": query, "variables": vars})
    if result.get("errors"):
        raise RuntimeError(json.dumps(result["errors"], ensure_ascii=False)[:300])
    return result["data"]


def rest_pages(resource):
    page = 1
    while True:
        rows = request(f"repos/{OWNER}/{REPO}/{resource}?state=open&per_page=100&page={page}")
        yield from rows
        if len(rows) < 100:
            return
        page += 1


ITEMS_Q = """query($p:ID!,$after:String){node(id:$p){... on ProjectV2{items(first:100,after:$after,archivedStates:[NOT_ARCHIVED]){
pageInfo{hasNextPage endCursor}
nodes{id own:fieldValueByName(name:%(own)s){... on ProjectV2ItemFieldTextValue{text}} note:fieldValueByName(name:%(note)s){... on ProjectV2ItemFieldTextValue{text}} fieldValueByName(name:%(status)s){... on ProjectV2ItemFieldSingleSelectValue{name}}
content{__typename
 ... on Issue{number title state repository{nameWithOwner} closedByPullRequestsReferences(first:10,includeClosedPrs:false){nodes{number isDraft state}}}
 ... on PullRequest{number title state repository{nameWithOwner} isDraft mergeable headRefName labels(first:20){nodes{name}}}}}}}}}""" % {
    k: json.dumps(FIELDS[k], ensure_ascii=False) for k in ("own", "note", "status")}

RESOLVE_Q = """query($o:String!,$n:Int!){%s(login:$o){projectV2(number:$n){id fields(first:100){nodes{
 ... on ProjectV2FieldCommon{id name dataType} ... on ProjectV2SingleSelectField{options{id name}}}}}}}"""


def resolve():
    """Resolve project, field and Status option ids by name once per process; option ids change when options are replaced."""
    global PROJECT, FIELD, NOTE_FIELD, OWN_FIELD
    if PROJECT is not None:
        return
    p = CONFIG["project"]
    node = gql(RESOLVE_Q % ("organization" if p.get("owner_type") == "organization" else "user"),
               o=p["owner"], n=p["number"])
    proj = (node.get("organization") or node.get("user") or {}).get("projectV2")
    if not proj:
        sys.exit(f"board-sync: project {p['owner']}/{p['number']} not found")
    by_name = {f["name"]: f for f in proj["fields"]["nodes"] if f.get("name")}
    FIELD_DEFS.update(by_name)
    if FIELDS["status"] not in by_name:
        sys.exit(f"board-sync: project has no field {FIELDS['status']!r}")
    FIELD = by_name[FIELDS["status"]]["id"]
    NOTE_FIELD = (by_name.get(FIELDS["note"]) or {}).get("id")
    OWN_FIELD = (by_name.get(FIELDS["own"]) or {}).get("id")
    OPT.clear()
    OPT.update({o["name"]: o["id"] for o in by_name[FIELDS["status"]].get("options") or ()})
    PROJECT = proj["id"]


def items():
    resolve()
    after, out = None, []
    while True:
        vars = {"p": PROJECT}
        if after:
            vars["after"] = after
        d = gql(ITEMS_Q, **vars)["node"]["items"]
        out += d["nodes"]
        if not d["pageInfo"]["hasNextPage"]:
            return out
        after = d["pageInfo"]["endCursor"]


BRANCH_REF = re.compile(r"^[^/]+/(\d+)-")
REF = re.compile(r"(?i)\b(?:refs?|part of|closes|fixes|resolves|follow-up to)\s*:?\s*#(\d+)")


def referenced_by_open_prs():
    """Issue numbers named by an open PR's body (Refs/Part of/Closes ...) or branch name (type/N-...), split by draft state; read over REST."""
    ready, draft = set(), set()
    OPEN_PRS.clear()
    for row in rest_pages("pulls"):
        pr = {"n": row["number"], "d": row["draft"], "b": row.get("body") or "",
              "l": [label["name"] for label in row["labels"]], "r": row["head"]["ref"],
              "h": row["head"]["sha"], "base": row["base"]["ref"]}
        refs = {int(m.group(1)) for m in REF.finditer(pr["b"])}
        b = BRANCH_REF.match(pr["r"])
        if b:
            refs.add(int(b.group(1)))
        pr["refs"] = refs
        pr["skip"] = pr["b"].startswith("archive")
        OPEN_PRS[pr["n"]] = pr
        if not pr["skip"]:
            (draft if pr["d"] else ready).update(refs)
    return ready, draft


MERGED_Q = """query($n:Int!,$o:String!,$r:String!){rateLimit{cost} repository(owner:$o,name:$r){issue(number:$n){
 timelineItems(itemTypes:[CROSS_REFERENCED_EVENT,CONNECTED_EVENT],last:50){nodes{__typename
 ... on CrossReferencedEvent{source{__typename ... on PullRequest{number merged mergedAt title state headRefName body repository{nameWithOwner}}}}
 ... on ConnectedEvent{subject{__typename ... on PullRequest{number merged mergedAt title state headRefName body repository{nameWithOwner}}}}}}}}}"""
GQL_COST = [0]
MERGED_CACHE = {}


def linked_prs(n):
    """Closed or merged PRs of this repo that reference issue n by body Refs/Closes, branch name or connection."""
    d = gql(MERGED_Q, n=n, o=OWNER, r=REPO)
    GQL_COST[0] += d["rateLimit"]["cost"]
    found = {}
    for node in d["repository"]["issue"]["timelineItems"]["nodes"]:
        connected = node["__typename"] == "ConnectedEvent"
        pr = node.get("subject" if connected else "source") or {}
        if pr.get("__typename") != "PullRequest" or pr["repository"]["nameWithOwner"] != f"{OWNER}/{REPO}":
            continue
        body = pr.get("body") or ""
        b = BRANCH_REF.match(pr["headRefName"])
        if body.startswith("archive") or not (connected or n in {int(m.group(1)) for m in REF.finditer(body)} or (b and int(b.group(1)) == n)):
            continue
        found[pr["number"]] = {"number": pr["number"], "merged": pr["merged"], "state": pr["state"],
                               "mergedAt": pr.get("mergedAt"), "title": pr.get("title") or "", "body": body}
    return list(found.values())


PARTIAL_TITLE = re.compile(r"(?i)\bpartial\b|部分")
PARTIAL_BODY = re.compile(r"(?i)\bpartial\b|部分交付")
AUTO_NOTE = "自动："
FALLBACK_NOTE = {}


def stage_without_open_pr(prs, n=None):
    """Stage from the most recently merged linked PR: 待派工 when it is partial or none merged, else 待验收."""
    merged = sorted((p for p in prs if p["merged"]), key=lambda p: (p.get("mergedAt") or "", p["number"]))
    if not merged:
        return READY, None
    last = merged[-1]
    ref = re.compile(rf"#{n}(?!\d)") if n is not None else None
    if PARTIAL_TITLE.search(last.get("title") or "") or (ref and any(
            ref.search(line) and PARTIAL_BODY.search(line) for line in (last.get("body") or "").splitlines())):
        return READY, last["number"]
    return ACCEPTANCE, last["number"]


def merged_or_dispatch(n):
    if n not in MERGED_CACHE:
        stage, m = stage_without_open_pr(linked_prs(n), n)
        MERGED_CACHE[n] = stage
        if stage == ACCEPTANCE:
            FALLBACK_NOTE[n] = m
    return MERGED_CACHE[n]


def note_text(m):
    return f"{AUTO_NOTE}关联 PR #{m} 已合并，交付是否完整待核对"


def write_note(item_id, n, current):
    """Write the 派工 note for a fallback 待验收 card unless a manual note is there; returns the action text or None."""
    m = FALLBACK_NOTE.get(n)
    if m is None or NOTE_FIELD is None or (current and not current.startswith(AUTO_NOTE)):
        return None
    text = note_text(m)
    if current == text:
        return None
    if not DRY:
        gql("""mutation($p:ID!,$i:ID!,$f:ID!,$t:String!){updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,value:{text:$t}}){projectV2Item{id}}}""",
            p=PROJECT, i=item_id, f=NOTE_FIELD, t=text)
    return f"#{n} 派工备注{'将写入' if DRY else '写入'}：{text}"


BATCH_LINE = re.compile(r"(?m)^- #(\d+) at ")
REVIEWING = ("cloud review", "local review", "remote review")
REVIEW_RUNNING = ", local review of the same head still running"
CI_WAIT = ("PR checks still running", "PR checks cancelled")


def train_verdicts():
    """Per-PR verdicts from the merge train's last real round (excluded.tsv, queue/), for each open PR's current head.

    A dry run takes minutes; these files are what the train itself decided, and what the inflight board reads."""
    if TRAIN is None:
        return {}
    state = os.path.dirname(TRAIN)
    same = lambda a, b: a.startswith(b) or b.startswith(a)
    out = {}
    try:
        rows = open(os.path.join(state, "excluded.tsv"), encoding="utf-8").read().splitlines()
    except OSError as e:
        print(f"读不到合并队列的排除记录（{e}），本次不改 PR 状态")
        return None
    for row in rows:
        if "\t" not in row:  # an empty train writes a bare newline
            continue
        n, head, *why = row.split("\t")
        if n.isdigit() and int(n) in OPEN_PRS and head and same(OPEN_PRS[int(n)]["h"], head):
            out[int(n)] = "\t".join(why)
    queued = os.path.join(state, "queue")
    for name in os.listdir(queued) if os.path.isdir(queued) else ():
        n, _, head = name.partition("-")
        if n.isdigit() and int(n) in OPEN_PRS and int(n) not in out and head and same(OPEN_PRS[int(n)]["h"], head):
            out[int(n)] = "candidate"
    return out


# Each active mark has a priority across queue lines and a board status.
QUEUE_STAGES = {"run": (3, IN_PROGRESS), "next": (2, READY), "wait": (2, BLOCKED), "owner": (1, RULING)}
QUEUE_MARKS = {}
QUEUE_ORDER = {}
QUEUE_PR_ISSUE = {}
ISSUE_QUIET = {}


def ready_waits(queue):
    """Ids of [wait] items whose targets are all delivered, via atc-reconcile's wait_delivered; empty when no snapshot."""
    waits = [it for it in queue["items"] if it["mark"] == "wait"]
    if not waits:
        return set()
    try:
        snap, status = reconcile.get_snapshot(900, queue["refs_all"], False, time.monotonic() + 90)
        if status.get("error"):
            print(f"wait snapshot {status.get('source')}: {str(status['error'])[:150]}")
    except Exception as e:
        snap = None
        print(f"wait snapshot failed: {type(e).__name__}: {str(e)[:150]}")
    refs = (snap or {}).get("refs") or {}
    return {it["id"] for it in waits if reconcile.wait_delivered(it, queue, refs)}


def read_queue():
    if train_followups is None:
        return {"items": [], "unparsed": []}
    os.environ.update(LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8", PYTHONIOENCODING="utf-8")
    try:
        record = train_followups.read_records(train_followups.default_records(),
                                              ["get", SOURCES["queue_record"]], timeout=5)
        data = record.get("data") if isinstance(record, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get("body"), str):
            raise train_followups.FollowupsError("queue record has no text body")
    except train_followups.FollowupsError as exc:
        print(f"Cannot read {SOURCES['queue_record']}: {exc}")
        return None

    queue = reconcile.parse_queue(data["body"])
    for number, reason, line in queue["unparsed"]:
        print(f"queue line {number} not parsed ({reason}): {line}")
    QUEUE_MARKS.clear()
    QUEUE_ORDER.clear()
    QUEUE_PR_ISSUE.clear()
    ready = queue["_ready"] = ready_waits(queue)
    for idx, item in enumerate(queue["items"]):
        mark = "next" if item["id"] in ready else item["mark"]
        if item["pr"] is not None:
            QUEUE_ORDER.setdefault(("PullRequest", item["pr"]), idx)
            if item["issues"]:
                QUEUE_PR_ISSUE.setdefault(item["pr"], item["issues"][0])
        for n in item["issues"]:
            QUEUE_ORDER.setdefault(("Issue", n), idx)
        if mark not in QUEUE_STAGES:
            continue
        links = [("Issue", n) for n in item["issues"]]
        if item["pr"] is not None:
            links.append(("PullRequest", item["pr"]))
        for key in links:
            if key not in QUEUE_MARKS or QUEUE_STAGES[mark][0] > QUEUE_STAGES[QUEUE_MARKS[key]][0]:
                QUEUE_MARKS[key] = mark
    return queue


def aggregate_issue_stages(queue):
    """Derive each issue's stage from the queue lines naming it by issue= braces, else from lines whose open PR links it."""
    ISSUE_QUIET.clear()
    braces, linked = {}, {}
    for it in queue["items"]:
        mark = "next" if it["id"] in queue.get("_ready", ()) else it["mark"]
        for n in it["issues"]:
            braces.setdefault(n, []).append(mark)
        for n in OPEN_PRS.get(it["pr"], {}).get("refs", set()):
            linked.setdefault(n, []).append(mark)
    owned = {**linked, **braces}
    for n, marks in owned.items():
        marks = set(marks)
        for mark in ("run", "next", "wait", "owner"):
            if mark in marks:
                QUEUE_MARKS[("Issue", n)] = mark
                break
        else:
            if "done" in marks and marks <= {"done", "later"}:
                ISSUE_QUIET[n] = ACCEPTANCE
    print(f"aggregate: {len(braces)} issues owned by braces, {len(owned) - len(braces)} by open-PR link only")


def has_dispatch(kind, n):
    numbers = {n}
    if kind == "PullRequest":
        numbers.update(OPEN_PRS.get(n, {}).get("refs", ()))
    else:  # work on an open PR that links this issue is work on the issue
        numbers.update(p for p, info in OPEN_PRS.items() if n in info.get("refs", ()))
    return bool(numbers & DISPATCH[0])


def work_stage(n, kind="PullRequest"):
    mark = QUEUE_MARKS.get((kind, n))
    if mark:
        return QUEUE_STAGES[mark][1]
    return IN_PROGRESS if has_dispatch(kind, n) else READY


def report_stale_runs(only_issues=None):
    for (kind, n), mark in sorted(QUEUE_MARKS.items()):
        if only_issues is not None and (kind != "Issue" or n not in only_issues):
            continue
        if mark == "run" and not has_dispatch(kind, n):
            print(f"stale-run: #{n} ({kind}), no dispatch in the 12-hour window")


def pr_stage(pr, current=None):
    n = pr["n"]
    held = "hold" in pr["l"]
    stage = None if held else (STAGES or {}).get(n)
    if ("PullRequest", n) in QUEUE_MARKS:
        return stage if stage in (MERGE, REVIEW) else work_stage(n)
    if "acceptance" in pr["l"]:
        return ACCEPTANCE
    if held:
        return work_stage(n)
    if pr["d"]:
        return IN_PROGRESS
    return stage or (current if TRAIN else REVIEW)  # without a merge-queue source an open ready PR is in review


def train_stages(verdicts, conflicting):
    """Board stage of each open PR from its train verdict; PRs without a recognised verdict are absent."""
    stages, based = {}, {}
    for n, why in verdicts.items():
        if why == "candidate" or why == "batch PR" or why.startswith("paused: "):
            stages[n] = MERGE
        elif why.startswith(REVIEWING) or REVIEW_RUNNING in why:
            stages[n] = REVIEW
        elif why.startswith(CI_WAIT) or why.startswith("local rerun of the tests"):
            stages[n] = MERGE
        elif why.startswith(("PR checks failed", "review findings", "unresolved review threads: ")):
            stages[n] = work_stage(n)
        elif why == "draft" or why.startswith("dropped from batch"):
            stages[n] = work_stage(n)
        elif why.startswith("base "):
            based[n] = why[5:]
        if n in conflicting and ("PullRequest", n) not in QUEUE_MARKS and stages.get(n) in (REVIEW, MERGE):
            stages[n] = work_stage(n)
    for n in conflicting - stages.keys():
        if n in OPEN_PRS and n not in based:
            stages[n] = work_stage(n)
    for pr in OPEN_PRS.values():
        if pr["r"].startswith("batch/"):
            for m in BATCH_LINE.finditer(pr["b"]):
                stages[int(m.group(1))] = MERGE
    heads = {pr["r"]: n for n, pr in OPEN_PRS.items()}
    for _ in range(5):
        for n, base in based.items():
            if heads.get(base) in stages:
                stages[n] = stages[heads[base]]
    return stages


REFS = (set(), set())
DISPATCH = (set(), set())
OPEN_PRS = {}
STAGES = None
REG = _path("dispatch_registry")


def dispatch_state():
    """Issues with a live dispatch (from board-dispatch-hook.py) and issues whose dispatches all ended."""
    try:
        with open(REG or "") as f:
            reg = json.load(f)
    except (OSError, ValueError):
        return set(), set()
    now = time.time()
    running, ended = set(), set()
    for rec in reg.values():
        live = rec.get("ended") is None and now - rec.get("at", 0) < 12 * 3600
        # a Codex or remote run names no issue; the hook's resolved target (its queue line's PR or issue) stands in
        (running if live else ended).update(_own_numbers(rec))
    return running, ended - running


DISPATCH_HOME = SOURCES.get("dispatch_home_repo") or CONFIG["repo"]  # repository of bare numbers in a shared dispatch registry


def _own_numbers(rec):
    """This repository's numbers of a registry entry: bare numbers count for the entry's repo (default DISPATCH_HOME), owner/name#N for that repo."""
    home, out = rec.get("repo") or DISPATCH_HOME, set()
    for t in rec.get("issues") or rec.get("target") or []:
        if isinstance(t, str):
            slug, _, n = t.rpartition("#")
            if slug == CONFIG["repo"] and n.isdigit():
                out.add(int(n))
        elif home == CONFIG["repo"]:
            out.add(t)
    return out


def only(numbers):
    """Sync just the requested issues after a dispatch."""
    global REFS, DISPATCH
    queue = read_queue()
    if queue is None:
        return
    resolve()
    REFS = referenced_by_open_prs()
    aggregate_issue_stages(queue)
    DISPATCH = dispatch_state()
    report_stale_runs(numbers)
    targets = []
    for n in numbers:
        d = gql("""query($n:Int!,$o:String!,$r:String!){repository(owner:$o,name:$r){issue(number:$n){number state
 closedByPullRequestsReferences(first:10,includeClosedPrs:false){nodes{number isDraft state}}
 projectItems(first:10){nodes{id project{id} note:fieldValueByName(name:%s){... on ProjectV2ItemFieldTextValue{text}} fieldValueByName(name:%s){... on ProjectV2ItemFieldSingleSelectValue{name}}}}}}}""" % (
            json.dumps(FIELDS["note"], ensure_ascii=False), json.dumps(FIELDS["status"], ensure_ascii=False)), n=n, o=OWNER, r=REPO)
        issue = d["repository"]["issue"]
        if not issue:
            continue
        issue["__typename"] = "Issue"
        for it in issue["projectItems"]["nodes"]:
            if it["project"]["id"] != PROJECT:
                continue
            cur = (it.get("fieldValueByName") or {}).get("name")
            targets.append((issue, it, cur))

    if any(issue["state"] == "OPEN" and cur not in HUMAN_SET and ("Issue", issue["number"]) not in QUEUE_MARKS
           and linked_open_prs(issue) for issue, _, cur in targets):
        verdicts = train_verdicts()
        if verdicts is None:
            return
        load_pr_stages(items(), verdicts)
    for issue, it, cur in targets:
        n = issue["number"]
        new = want(issue, cur)
        if new and new != cur and set_status(it["id"], new):
            print(f"#{n} {cur} → {new}")
            if new == ACCEPTANCE:
                line = write_note(it["id"], n, (it.get("note") or {}).get("text"))
                if line:
                    print(line)


def linked_open_prs(issue):
    n = issue["number"]
    linked = {p["number"] for p in issue["closedByPullRequestsReferences"]["nodes"] if p["state"] == "OPEN"}
    linked.update(m for m, pr in OPEN_PRS.items() if n in pr["refs"])
    return [OPEN_PRS[m] for m in linked if m in OPEN_PRS and not OPEN_PRS[m]["skip"]]


def want(c, current):
    t = c.get("__typename")
    if t not in ("Issue", "PullRequest"):
        return current
    n = c["number"]
    mark = QUEUE_MARKS.get((t, n)) if our_repo(c) else None
    if mark and current in HUMAN_SET:
        if work_stage(n, t) != current:
            print(f"queue {mark}, card {current} #{n}")
        return current
    if c["state"] in ("CLOSED", "MERGED") and our_repo(c):
        return DONE
    if not our_repo(c) or current in HUMAN_SET:
        return current
    if t == "Issue":
        work = work_stage(n, t)
        if mark:
            return work
        linked = linked_open_prs(c)
        if linked:
            stages = [pr_stage(p, BOARD_PR.get(p["n"])) for p in linked]
            stages = sorted((s for s in stages if s in RANK), key=lambda s: (RANK[s], s != IN_PROGRESS))
            return stages[0] if stages else current
        if current in (READY, BLOCKED, IN_PROGRESS) and ISSUE_QUIET.get(n) == ACCEPTANCE and work != IN_PROGRESS:
            return ACCEPTANCE
        if current and current not in (REVIEW, MERGE):
            return work if current == IN_PROGRESS else current
        quiet = ISSUE_QUIET.get(n)
        if quiet and work != IN_PROGRESS:
            return quiet
        if current in (None, IN_PROGRESS, READY, BLOCKED):
            if n in REFS[0]:
                return REVIEW
            if n in REFS[1]:
                return IN_PROGRESS
        if work == IN_PROGRESS and n not in REFS[0] and current in (None, READY, BLOCKED, IN_PROGRESS, REVIEW):
            return IN_PROGRESS
        if n in DISPATCH[1] and current == IN_PROGRESS and n not in REFS[0] | REFS[1]:
            return READY
        if current in (REVIEW, MERGE) and n not in REFS[0] | REFS[1] and work != IN_PROGRESS:
            return merged_or_dispatch(n)
        return work if current in (BLOCKED, IN_PROGRESS) else current
    pr = {"n": n, "l": [label["name"] for label in c["labels"]["nodes"]], "d": c["isDraft"]}
    return pr_stage(pr, current) or (work_stage(n) if current == BLOCKED else None)


def set_status(item_id, name):
    """Write one card's status; False when the board has no such option yet."""
    if name not in OPT:
        MISSING.add(name)
        return False
    if DRY:
        return True
    gql("""mutation($p:ID!,$i:ID!,$f:ID!,$o:String!){updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,value:{singleSelectOptionId:$o}}){projectV2Item{id}}}""",
        p=PROJECT, i=item_id, f=FIELD, o=OPT[name])
    return True


MISSING = set()


def archive_item(item_id):
    """Archive one card (reversible); merged PRs leave the board."""
    gql("""mutation($p:ID!,$i:ID!){archiveProjectV2Item(input:{projectId:$p,itemId:$i}){item{id}}}""", p=PROJECT, i=item_id)


def remove_item(item_id):
    """Drop one card; merge-train batch PRs are plumbing, not work items."""
    gql("""mutation($p:ID!,$i:ID!){deleteProjectV2Item(input:{projectId:$p,itemId:$i}){deletedItemId}}""", p=PROJECT, i=item_id)


def add_item(content_id):
    return gql("""mutation($p:ID!,$c:ID!){addProjectV2ItemById(input:{projectId:$p,contentId:$c}){item{id}}}""",
               p=PROJECT, c=content_id)["addProjectV2ItemById"]["item"]["id"]


def add_with_status(content_id, status):
    """Add a card and set its Status; False when the board lacks that option (the card stays without a Status)."""
    if DRY:
        if status not in OPT:
            MISSING.add(status)
        return status in OPT
    return set_status(add_item(content_id), status)


def open_issues():
    out = []
    for row in rest_pages("issues"):
        if "pull_request" not in row:
            out.append({"number": row["number"], "node_id": row["node_id"], "labels": row["labels"]})
            if len(out) == 500:
                break
    return out


def open_prs():
    out = []
    for row in rest_pages("pulls"):
        out.append({"number": row["number"], "node_id": row["node_id"], "isDraft": row["draft"],
                    "labels": row["labels"], "headRefName": row["head"]["ref"]})
        if len(out) == 200:
            break
    return out


TRIAGE = CONFIG["triage"]
DONE_LABELS = set(TRIAGE["done_labels"])
DEFERRED_LABELS = set(TRIAGE["deferred_labels"])
PRELAUNCH_LABELS = set(TRIAGE["ready_labels"])


def new_issue_status(labels):
    """New issues: ready labels → ready; unlabelled → ruling, never backlog."""
    if labels & DONE_LABELS:
        return DONE
    if labels & DEFERRED_LABELS:
        return DEFERRED
    return READY if labels & PRELAUNCH_LABELS else RULING


MIN_GRAPHQL = 1500


def graphql_remaining():
    """Remaining GraphQL points, or 0 after naming the failure (a failed query is not an exhausted quota)."""
    try:
        return gql("{rateLimit{remaining}}")["rateLimit"]["remaining"]
    except subprocess.CalledProcessError as e:
        print(f"GraphQL 配额查询失败（coordinator 退出码 {e.returncode}）：{(e.stderr or '').strip()[:200]}")
        return 0
    except Exception as e:
        print(f"GraphQL 配额查询失败：{type(e).__name__}: {str(e)[:200]}")
        return 0


HOOK = _path("dispatch_hook")


def reap_dispatches():
    """Close cards of ended agents first (no queries, batched mutations) so dispatch_state() sees them this run."""
    if HOOK is None:
        return
    try:
        out = subprocess.run([sys.executable, HOOK, "reap"], capture_output=True, text=True, timeout=180).stdout
    except Exception as e:
        out = f"reap failed: {type(e).__name__}: {e}\n"
    for line in out.splitlines():
        print(line)


def load_pr_stages(cards, verdicts):
    global STAGES
    BOARD_PR.clear()
    conflicting = set()
    for card in cards:
        pr = card.get("content") or {}
        if pr.get("__typename") != "PullRequest" or not our_repo(pr):
            continue
        n = pr["number"]
        BOARD_PR[n] = (card.get("fieldValueByName") or {}).get("name")
        if pr.get("mergeable") == "CONFLICTING":
            conflicting.add(n)
    STAGES = train_stages(verdicts, conflicting)


def removes_batch_card(c, cur):
    """A merge-queue batch PR card leaves the board; only where a merge-queue source says batch/ branches are its plumbing."""
    return (TRAIN is not None and c.get("__typename") == "PullRequest" and our_repo(c) and cur not in HUMAN_SET
            and (c.get("headRefName") or "").startswith("batch/"))


def our_repo(content):
    return (content.get("repository") or {}).get("nameWithOwner", f"{OWNER}/{REPO}") == f"{OWNER}/{REPO}"


def list_issue_candidates(queue):
    open_numbers = set()
    for card in items():
        issue = card.get("content") or {}
        if issue.get("__typename") == "Issue" and issue["state"] == "OPEN" and our_repo(issue):
            open_numbers.add(str(issue["number"]))
    for item in queue["items"]:
        if item["mark"] not in QUEUE_STAGES or item["pr"] is not None or item["issues"]:
            continue
        mentions = re.findall(r"(?<![\w&/])#([0-9]+)(?!\w)", item["arg"] + " " + item["text"], re.ASCII)
        matches = open_numbers.intersection(mentions)
        if len(matches) == 1:
            print(f"{item['id']} → #{matches.pop()}")


OWN_REF = re.compile(r"(?i)\b(?:refs?|part of|closes)\s*:?\s*#(\d+)")
OWN_STATUS = {IN_PROGRESS, REVIEW, MERGE, READY}
ACTIVE = (IN_PROGRESS, REVIEW, MERGE)
MAX_MOVES = 40
BATCH = 20
ISSUE_TITLES = {}


def short_title(n, title):
    return f"#{n} {(title or '').strip()[:24]}".rstrip()


def issue_title(n, board_titles):
    if n in board_titles:
        return board_titles[n]
    if n not in ISSUE_TITLES:
        try:
            ISSUE_TITLES[n] = request(f"repos/{OWNER}/{REPO}/issues/{n}").get("title") or ""
        except Exception as e:
            print(f"issue #{n} title read failed: {type(e).__name__}: {str(e)[:150]}")
            ISSUE_TITLES[n] = ""
    return ISSUE_TITLES[n]


def own_field():
    """Id of the owner text field; created when missing, None in a dry run or on error."""
    if OWN_FIELD:
        return OWN_FIELD
    if DRY:
        print(f"{FIELDS['own']} field missing (dry run)")
        return None
    d = gql("""mutation($p:ID!,$n:String!){createProjectV2Field(input:{projectId:$p,dataType:TEXT,name:$n}){projectV2Field{... on ProjectV2Field{id}}}}""",
            p=PROJECT, n=FIELDS["own"])
    return d["createProjectV2Field"]["projectV2Field"]["id"]


def run_batches(parts):
    """Run aliased mutations in chunks; log failures and return how many chunks failed."""
    failed = 0
    for i in range(0, len(parts), BATCH):
        chunk = parts[i:i + BATCH]
        try:
            gql("mutation{" + " ".join(f"a{j}: {m}" for j, m in enumerate(chunk)) + "}")
        except Exception as e:
            failed += 1
            detail = (getattr(e, "stderr", "") or getattr(e, "stdout", "") or str(e)).strip()
            print(f"batch write failed ({len(chunk)} items): {detail[-300:]}")
    return failed


def q(text):
    return json.dumps(text, ensure_ascii=False)


def owner_of(c):
    """Owning issue number of an issue or PR card: itself, queue issue=, first body ref, else the PR itself."""
    n = c["number"]
    if c["__typename"] == "Issue":
        return n
    if n in QUEUE_PR_ISSUE:
        return QUEUE_PR_ISSUE[n]
    m = OWN_REF.search((OPEN_PRS.get(n) or {}).get("b", ""))
    return int(m.group(1)) if m else n


def ownership_and_order(its, final):
    """Write 所属 on active cards and move PR cards directly under their owning issue; returns (writes, moves)."""
    try:
        fid = own_field()
    except Exception as e:
        print(f"所属 field setup failed: {type(e).__name__}: {str(e)[:200]}")
        fid = None
    cards = []
    for it in its:
        c = it.get("content") or {}
        if c.get("__typename") in ("Issue", "PullRequest") and our_repo(c):
            cards.append((it, c, final.get(it["id"])))
    titles = {c["number"]: c.get("title") or "" for it, c, _ in cards if c["__typename"] == "Issue"}
    parts, writes = [], 0
    owner = {}
    for it, c, st in cards:
        if st not in OWN_STATUS:
            continue
        o = owner[it["id"]] = owner_of(c)
        text = short_title(o, c.get("title") if o == c["number"] else issue_title(o, titles))
        if fid and (it.get("own") or {}).get("text") != text:
            parts.append(f'updateProjectV2ItemFieldValue(input:{{projectId:{q(PROJECT)},itemId:{q(it["id"])},fieldId:{q(fid)},value:{{text:{q(text)}}}}}){{projectV2Item{{id}}}}')
            writes += 1
    if not DRY:
        run_batches(parts)
    order = [it["id"] for it in its]
    issue_card = {c["number"]: it["id"] for it, c, st in cards if c["__typename"] == "Issue" and st in ACTIVE}
    prs = {}
    for it, c, st in cards:
        if c["__typename"] == "PullRequest" and st in ACTIVE:
            prs.setdefault(owner[it["id"]], []).append((QUEUE_ORDER.get(("PullRequest", c["number"]), 10**6), c["number"], it["id"]))
    wanted = []
    for o, members in prs.items():
        members.sort()
        anchor = issue_card.get(o)
        seq = [m[2] for m in members]
        if anchor is None:
            anchor, seq = seq[0], seq[1:]
        for mid in seq:
            wanted.append((anchor, mid))
            anchor = mid
    moves = []
    for after, mid in wanted:
        pos = order.index(after)
        if pos + 1 < len(order) and order[pos + 1] == mid:
            continue
        order.remove(mid)
        order.insert(order.index(after) + 1, mid)
        moves.append((mid, after))
    dropped = max(0, len(moves) - MAX_MOVES)
    moves = moves[:MAX_MOVES]
    if dropped:
        print(f"position moves over cap {MAX_MOVES}: {dropped} dropped this run")
    if not DRY:
        mp = [f'updateProjectV2ItemPosition(input:{{projectId:{q(PROJECT)},itemId:{q(m)},afterId:{q(a)}}}){{clientMutationId}}' for m, a in moves]
        run_batches(mp)
    return writes, len(moves)


STATE_FILES = {k: os.path.expanduser(v) for k, v in CONFIG.get("state_files", {}).items() if v}
ORPHANS_FILE = STATE_FILES.get("ruling_orphans")
LEDGER_LINE = re.compile(r"^D-\d+-\d+ \| (\S+)")
ISSUE_REF = re.compile(r"(?<![\w&/])#(\d+)\b")


def ruling_orphans(its, ledger_body, final=None):
    """Open 待裁定 cards whose number appears in no open or later line of the Owner decisions ledger."""
    named = set()
    for line in ledger_body.splitlines():
        m = LEDGER_LINE.match(line)
        if m and m.group(1) in ("open", "later"):
            named |= {int(x) for x in ISSUE_REF.findall(line)}
    out = []
    for it in its:
        c = it.get("content") or {}
        cur = (final or {}).get(it["id"], (it.get("fieldValueByName") or {}).get("name"))
        if cur == RULING and c.get("state") == "OPEN" and our_repo(c) and c.get("number") not in named:
            out.append({"number": c["number"], "title": c.get("title") or "", "kind": c["__typename"]})
    return out


def ledger_body():
    """Body of the configured Owner decisions ledger record; raises when unreadable."""
    r = subprocess.run(["/usr/bin/python3", _path("records_tool"), "get", SOURCES["decisions_ledger"]],
                       capture_output=True, text=True, timeout=60, env=dict(os.environ, RECORDS_ACTOR="board-sync"))
    return json.loads(r.stdout)["data"]["body"]


def write_ruling_orphans(its, final):
    """Write the orphan list, or an error when the ledger cannot be read."""
    if not (ORPHANS_FILE and SOURCES.get("decisions_ledger")):
        return None
    doc = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        doc["orphans"] = ruling_orphans(its, ledger_body(), final)
    except Exception as e:
        doc.pop("orphans", None)
        doc["error"] = str(e)[:200]
    tmp = ORPHANS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, ORPHANS_FILE)
    return doc


BOARD_ORPHANS_FILE = STATE_FILES.get("board_orphans")
ORPHAN_COLUMNS = (READY, BLOCKED, IN_PROGRESS)


def board_orphans(its, queue, final):
    """Open board issues in 待派工, 等前置 or 进行中 that no queue line names by issue= or through its open PR."""
    owned = set()
    for it in queue["items"]:
        owned.update(it["issues"])
        owned.update(OPEN_PRS.get(it["pr"], {}).get("refs", set()))
    out = []
    for it in its:
        c = it.get("content") or {}
        col = final.get(it["id"], (it.get("fieldValueByName") or {}).get("name"))
        if (c.get("__typename") == "Issue" and c.get("state") == "OPEN" and our_repo(c)
                and col in ORPHAN_COLUMNS and c["number"] not in owned):
            out.append({"n": c["number"], "column": col, "title": c.get("title") or ""})
    return out


def write_board_orphans(its, queue, final):
    """Rewrite the board-orphans state file and print one line per orphan; without a queue source there is nothing to own cards."""
    if train_followups is None:
        return []
    orphans = board_orphans(its, queue, final)
    doc = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "orphans": orphans}
    if BOARD_ORPHANS_FILE:
        tmp = BOARD_ORPHANS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False)
        os.replace(tmp, BOARD_ORPHANS_FILE)
    for o in orphans:
        print(f"board orphan #{o['n']} {o['column']} {o['title']}")
    return orphans


WORKFLOWS_Q = """query($o:String!,$n:Int!){%s(login:$o){projectV2(number:$n){workflows(first:50){nodes{name enabled}}}}}"""
OPTION_USE_Q = """query($p:ID!,$after:String){node(id:$p){... on ProjectV2{items(first:100,after:$after,archivedStates:[%s]){
pageInfo{hasNextPage endCursor} nodes{isArchived %s}}}}}"""


def option_usage(archived=False):
    """Per single-select field and option: [active, archived] item counts; archived items are read only on request."""
    counts = {name: {o["name"]: [0, 0] for o in f["options"]} for name, f in FIELD_DEFS.items() if f.get("options") is not None}
    names = list(counts)
    values = " ".join(f'f{i}:fieldValueByName(name:{json.dumps(n, ensure_ascii=False)}){{... on ProjectV2ItemFieldSingleSelectValue{{name}}}}'
                      for i, n in enumerate(names))
    query = OPTION_USE_Q % ("ARCHIVED,NOT_ARCHIVED" if archived else "NOT_ARCHIVED", values)
    after = None
    while True:
        d = gql(query, p=PROJECT, **({"after": after} if after else {}))["node"]["items"]
        for it in d["nodes"]:
            for i, field in enumerate(names):
                v = (it.get(f"f{i}") or {}).get("name")
                if v in counts[field]:
                    counts[field][v][1 if it["isArchived"] else 0] += 1
        if not d["pageInfo"]["hasNextPage"]:
            return counts
        after = d["pageInfo"]["endCursor"]


def drift(queue):
    """What the next sync would change, plus evidence the sync leaves alone; reads only."""
    global REFS, DISPATCH
    import contextlib
    import io
    out = {"moves": [], "notes": [], "open_done": []}
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        REFS = referenced_by_open_prs()
        aggregate_issue_stages(queue)
        verdicts = train_verdicts() if OPEN_PRS else {}
        if verdicts is None:
            out["error"] = "merge queue verdicts unreadable"
            return out
        DISPATCH = dispatch_state()
        report_stale_runs()
        its = items()
        load_pr_stages(its, verdicts)
        final = {}
        for it in its:
            c = it.get("content") or {}
            if not c:
                continue
            cur = final[it["id"]] = (it.get("fieldValueByName") or {}).get("name")
            kind = "PR " if c.get("__typename") == "PullRequest" else ""
            if c.get("__typename") == "Issue" and c.get("state") == "OPEN" and cur == DONE and our_repo(c):
                labels = {label["name"] for label in request(f"repos/{OWNER}/{REPO}/issues/{c['number']}").get("labels", [])}
                if not labels & DONE_LABELS:  # triage puts open record issues in done on purpose
                    out["open_done"].append(f"#{c['number']} {c.get('title') or ''}")
            if removes_batch_card(c, cur):
                out["moves"].append(f"PR #{c['number']} 合并队列批次，将移出看板")
                continue
            if kind and c.get("state") == "MERGED" and our_repo(c) and cur not in ACTIVE:
                out["moves"].append(f"PR #{c['number']} 已合并，将归档")
                continue
            new = want(c, cur)
            if new and new != cur:
                final[it["id"]] = new
                out["moves"].append(f"{kind}#{c['number']} {cur} → {new}{'' if new in OPT else '（看板无此选项）'}")
        out["board_orphans"] = board_orphans(its, queue, final) if train_followups is not None else []
        if SOURCES.get("decisions_ledger"):
            try:
                out["ruling_orphans"] = ruling_orphans(its, ledger_body(), final)
            except Exception as e:
                out["ruling_orphans_error"] = str(e)[:200]
    out["notes"] = [line for line in buf.getvalue().splitlines() if line.startswith(("queue ", "stale-run:"))]
    return out


def doctor(as_json=False, archived=False):
    """Read-only report: built-in workflows against policy, field options and their use, and status drift."""
    global DRY
    DRY = True
    resolve()
    p = CONFIG["project"]
    kind = "organization" if p.get("owner_type") == "organization" else "user"
    flows = gql(WORKFLOWS_Q % kind, o=p["owner"], n=p["number"])[kind]["projectV2"]["workflows"]["nodes"]
    policy = CONFIG.get("workflows", {})
    report = {
        "workflows": [dict(w, expected=policy.get(w["name"])) for w in flows],
        "status_missing": sorted(set(STATUS.values()) - set(OPT)),
        "status_unconfigured": sorted(set(OPT) - set(STATUS.values())),
        "options": option_usage(archived),
    }
    queue = read_queue()
    report["drift"] = drift(queue) if queue is not None else {"error": "queue record unreadable"}
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return report
    print("内置工作流：")
    for w in report["workflows"]:
        flag = "" if w["expected"] is None or w["expected"] == w["enabled"] else f"  ≠ 配置要求{'开' if w['expected'] else '关'}"
        print(f"  {'开' if w['enabled'] else '关'} {w['name']}{'  （配置未列出）' if w['expected'] is None else flag}")
    for label, names in (("配置有、看板缺的状态", report["status_missing"]), ("看板有、配置未列的状态", report["status_unconfigured"])):
        if names:
            print(f"{label}：{'、'.join(names)}")
    print(f"单选字段选项使用数（未归档/已归档{'' if archived else '，已归档未统计，加 --archived 统计'}）：")
    for field, opts in report["options"].items():
        print(f"  {field}：" + "；".join(f"{o} {a}/{b if archived else '-'}{' 未使用' if archived and a + b == 0 else ''}"
                                        for o, (a, b) in opts.items()))
    d = report["drift"]
    if d.get("error"):
        print(f"状态核对未运行：{d['error']}")
        return report
    print(f"下次同步将改动 {len(d['moves'])} 条：")
    for line in d["moves"]:
        print("  " + line)
    print(f"同步不改、但与证据不符 {len(d['notes']) + len(d['open_done'])} 条：")
    for line in d["notes"]:
        print("  " + line)
    for line in d["open_done"]:
        print(f"  未关闭却在{DONE}：{line}")
    print(f"无队列行的执行列卡片 {len(d['board_orphans'])} 条" + "".join(f"\n  #{o['n']} {o['column']} {o['title']}" for o in d["board_orphans"]))
    if "ruling_orphans" in d:
        print(f"{RULING}且台账无对应行 {len(d['ruling_orphans'])} 条" + "".join(f"\n  #{o['number']} {o['title']}" for o in d["ruling_orphans"]))
    elif d.get("ruling_orphans_error"):
        print(f"台账读取失败：{d['ruling_orphans_error']}")
    return report


def main(issue_candidates=None):
    global REFS, DISPATCH
    if issue_candidates is None:
        issue_candidates = "--issue-candidates" in sys.argv
    queue = read_queue()
    if queue is None:
        print("board-sync: queue record unreadable, no sync run", file=sys.stderr)
        sys.exit(1)
    if issue_candidates:
        list_issue_candidates(queue)
        return
    remaining = graphql_remaining()
    if remaining < MIN_GRAPHQL:
        print(f"GraphQL 剩余 {remaining}，跳过本次同步")
        sys.exit(0)
    resolve()
    REFS = referenced_by_open_prs()
    aggregate_issue_stages(queue)
    verdicts = train_verdicts() if OPEN_PRS else {}
    if verdicts is None:
        return
    if not DRY:
        reap_dispatches()
    DISPATCH = dispatch_state()
    report_stale_runs()
    its = items()
    load_pr_stages(its, verdicts)
    on_board, on_board_prs = set(), set()
    changed, pending, final = [], [], {}
    for it in its:
        c = it.get("content") or {}
        if not c:
            continue
        cur = (it.get("fieldValueByName") or {}).get("name")
        final[it["id"]] = cur
        if our_repo(c):
            if c.get("__typename") == "Issue":
                on_board.add(c["number"])
            elif c.get("__typename") == "PullRequest":
                on_board_prs.add(c["number"])
                if removes_batch_card(c, cur):
                    if not DRY:
                        remove_item(it["id"])
                    changed.append(f"PR #{c['number']} 合并队列批次，移出看板")
                    continue
        if c.get("__typename") == "PullRequest" and c.get("state") == "MERGED" and our_repo(c) and cur not in ACTIVE:
            if not DRY:
                archive_item(it["id"])
            changed.append(f"PR #{c['number']} 已合并，移出看板（归档）")
            continue
        new = want(c, cur)
        if new and new != cur and set_status(it["id"], new):
            final[it["id"]] = new
            changed.append(f"{'PR ' if c.get('__typename') == 'PullRequest' else ''}#{c['number']} {cur} → {new}")
            if new == ACCEPTANCE and c.get("__typename") == "Issue":
                line = write_note(it["id"], c["number"], (it.get("note") or {}).get("text"))
                if line:
                    changed.append(line)
        elif new and new != cur:
            pending.append(f"#{c['number']} {cur} → {new}")
    own_writes, own_moves = ownership_and_order(its, final)
    write_ruling_orphans(its, final)
    write_board_orphans(its, queue, final)
    added = []
    for i in open_issues():
        if i["number"] in on_board:
            continue
        if ("Issue", i["number"]) in QUEUE_MARKS:
            status = work_stage(i["number"], "Issue")
        else:
            status = new_issue_status({l["name"] for l in i.get("labels", [])})
        line = f"#{i['number']} 新加入 → {status}"
        (added if add_with_status(i["node_id"], status) else pending).append(line)
    for p in open_prs():
        if p["number"] in on_board_prs or p["headRefName"].startswith("batch/"):
            continue
        pr = {"n": p["number"], "l": [label["name"] for label in p["labels"]], "d": p["isDraft"]}
        status = pr_stage(pr) or (IN_PROGRESS if p["isDraft"] else REVIEW)
        if status not in OPT:
            status = REVIEW
        line = f"PR #{p['number']} 新加入 → {status}"
        (added if add_with_status(p["node_id"], status) else pending).append(line)
    for line in changed + added:
        print(line)
    if pending:
        print(f"看板缺少选项 {'、'.join(sorted(MISSING))}，以下 {len(pending)} 条未写入：")
        for line in pending:
            print("  " + line)
    print(f"所属 写入 {own_writes} 条，位置移动 {own_moves} 条{'（试运行）' if DRY else ''}")
    print(f"GraphQL rateLimit cost（合并 PR 查询）：{GQL_COST[0]}")
    print(f"看板同步完成：改动 {len(changed)} 条，新加入 {len(added)} 条{'（试运行）' if DRY else ''}")


if __name__ == "__main__":
    import argparse  # unknown arguments and --help exit before any board write
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    ap.add_argument("command", nargs="?", choices=["doctor"], help="doctor: read-only report, writes nothing")
    ap.add_argument("--config", metavar="PATH", help="config file (default: board-sync.json beside this script)")
    ap.add_argument("--json", action="store_true", help="doctor: print the report as JSON")
    ap.add_argument("--archived", action="store_true", help="doctor: also count field options on archived items (slow)")
    ap.add_argument("--dry-run", action="store_true", help="preview changes without writing to the board")
    ap.add_argument("--only", metavar="N,M", help="sync only these issue numbers")
    ap.add_argument("--issue-candidates", action="store_true", help="list unlinked queue lines that mention a single open board issue")
    args = ap.parse_args()
    DRY = args.dry_run
    if args.command == "doctor":
        doctor(args.json, args.archived)
    elif args.only and not args.issue_candidates:
        only([int(x) for x in args.only.split(",") if x])
    else:
        main(args.issue_candidates)
