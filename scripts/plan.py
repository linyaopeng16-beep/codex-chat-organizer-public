"""Plan same-project sidebar placements. Read JSON on stdin, emit JSON on stdout."""
from bisect import bisect_left
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from uuid import UUID


TAGS = ("AI", "视频", "C4D", "学习", "文件", "小说", "建模", "网站")
RANK = {tag: index for index, tag in enumerate(TAGS)}
ALL_LOCAL = "all-local"  # Scope for section receipts only, never a thread's project ID.


class PlanError(ValueError):
    """Only these messages can be returned without exposing input data."""


def check(ok, reason):
    if not ok:
        raise PlanError(reason)


def local_project(value):
    return isinstance(value, str) and bool(re.fullmatch(r"local-[A-Za-z0-9_-]+", value))


def parse(request, *, all_local=False):
    fields = {"focus", "rows"} if all_local else {"projectId", "lead", "focus", "rows"}
    check(isinstance(request, dict) and set(request) <= fields,
          "只接受排位元数据")
    project = ALL_LOCAL if all_local else request["projectId"]
    check(all_local or local_project(project), "非本机项目")
    check(isinstance(request["rows"], list), "rows 必须是列表")
    rows = {}
    for row in request["rows"]:
        check(isinstance(row, dict) and set(row) <= {
            "id", "kind", "hostId", "projectId", "tag", "createdAt", "archived"
        }, "请移除标题、摘要和排位无关字段")
        tid, tag, created = row["id"], row["tag"], row["createdAt"]
        original = row["projectId"]  # Explicit null is distinct from a missing field.
        valid = (original is None or local_project(original)) if all_local else original == project
        check(row["kind"] == "codex" and row["hostId"] == "local"
              and valid and row.get("archived", False) is False,
              "存在跨项目、跨设备或已归档的条目")
        check(isinstance(tid, str) and str(UUID(tid)) == tid and tid not in rows,
              "对话 ID 无效或重复")
        check(type(created) is int and 0 < created < 10**11, "创建时间应为 Unix 整数秒")
        check(isinstance(tag, str) and tag.strip() == tag
              and re.fullmatch(r"[^【】\x00-\x1f]+", tag), "分类名须非空且不含括号或控制字符")
        rows[tid] = (tag, created)
    for key in ("lead", "focus"):
        check(request.get(key) is None or request[key] in rows, key + " 不在输入列表内")
    return project, rows


def sidebar(db, project, rows):
    """Read only matching local sidebar metadata, never thread contents."""
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    profiles = db.execute("""
        SELECT s.scope, s.value FROM settings s
        JOIN settings c USING(scope) JOIN settings p USING(scope)
        WHERE s.key='flat-project-sidebar-preferences-v1'
          AND c.key='sidebar-custom-sections-v3' AND json_type(c.value)='object'
          AND p.key='unified-sidebar-pinned-order-v1' AND json_type(p.value)='array'
    """).fetchall()
    check(len(profiles) == 1, "无法唯一确认侧栏配置")
    scope, raw = profiles[0]
    prefs = json.loads(raw)
    check(prefs.get("mode") == "project" and prefs.get("projectSortMode") == "manual",
          "侧栏未按项目手动排序")

    def setting(key, item):
        record = db.execute("""
            SELECT json_extract(value, ?) FROM settings WHERE scope='global' AND key=?
        """, ('$."' + item + '"', key)).fetchone()
        return record and record[0]

    saved = setting("sidebar-project-thread-orders", project)
    check(saved, "未找到该项目的手动顺序")
    raw_order = json.loads(saved)["threadIds"]
    check(isinstance(raw_order, list) and all(isinstance(x, str) for x in raw_order),
          "未识别侧栏顺序格式")
    aliases = dict(db.execute("""
        SELECT b.key, b.value FROM settings s, json_each(s.value) b
        WHERE s.scope=? AND s.key='client-thread-bindings-v1'
          AND b.key LIKE 'client-new-thread:%' AND b.value IN (SELECT value FROM json_each(?))
    """, (scope, json.dumps(list(rows)))))
    # Count protected IDs under both the stable ID and any known client alias.
    protected = set()
    for (key,) in db.execute("""
        SELECT DISTINCT r.value FROM settings s, json_each(?) r
        WHERE s.scope IN (?, 'global') AND s.key IN ('sidebar-custom-sections-v3',
            'unified-sidebar-pinned-order-v1', 'pinned-thread-ids')
          AND instr(s.value, r.value)>0
    """, (json.dumps([*rows, *aliases]), scope)):
        protected.add(aliases.get(key, key))
    eligible = rows.keys() - protected
    for tid in eligible:
        assignment = json.loads(setting("thread-project-assignments", tid) or "{}")
        host = setting("thread-project-membership-host-ids", tid)
        check(assignment.get("projectKind") == "local" and assignment.get("projectId") == project
              and host == "local", "本机项目归属尚未确认，请稍后重试")
    stable = eligible.intersection(raw_order)
    alias_only = eligible - stable
    order = []
    for item in raw_order:
        if item in stable:
            order.append(item)
        elif aliases.get(item) in alias_only:
            order.append(aliases[item])
    check(set(order) == eligible and len(order) == len(eligible),
          "手动顺序尚未同步或本机绑定冲突")
    return order


def placement(order, desired, focus):
    if order == desired:
        return []
    if focus and desired[-1] != focus:
        return [{"threadId": focus, "beforeThreadId": desired[desired.index(focus) + 1]}]

    # A before-only move cannot make a moved item the final item. Keep a longest
    # increasing subsequence of original positions ending at the desired tail.
    positions = {tid: i for i, tid in enumerate(order)}
    ends, previous = [], {}
    for tid in desired:
        pos = positions[tid]
        i = bisect_left(ends, pos)
        previous[tid] = order[ends[i - 1]] if i else None
        ends[i:i + 1] = [pos]
    keep = set()
    cur = desired[-1]
    while cur:
        keep.add(cur)
        cur = previous[cur]
    return [{"threadId": desired[i], "beforeThreadId": desired[i + 1]}
            for i in range(len(desired) - 2, -1, -1) if desired[i] not in keep]


def plan(request):
    project, rows = parse(request)
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    path = (home / ".codex-global-state.sqlite").absolute()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        order = sidebar(db, project, rows)
    focus, lead = request.get("focus"), request.get("lead")

    def rank(tid):
        tag, created = rows[tid]
        return RANK.get(tag, len(TAGS)), tag, tid != lead, -created, tid

    if focus:
        check(focus in order, "当前对话为置顶或自定义分区条目，跳过排序")
        desired = [tid for tid in order if tid != focus]
        peers = [i for i, tid in enumerate(desired) if rows[tid][0] == rows[focus][0]]
        candidates = peers or range(len(desired))
        end = peers[-1] + 1 if peers else len(desired)
        desired.insert(next((i for i in candidates if rank(focus) < rank(desired[i])), end), focus)
    else:
        desired = sorted(order, key=rank)
    return dict(order=order, desired=desired, moves=placement(order, desired, focus), warnings=[])


def main():
    try:
        result = plan(json.loads(sys.stdin.buffer.read()))
    except (ValueError, TypeError, KeyError, AttributeError, OSError, sqlite3.Error) as exc:
        message = str(exc) if isinstance(exc, PlanError) else "输入或本机侧栏设置无法确认，未生成移动计划"
        print(json.dumps(dict(order=[], desired=[], moves=[], warnings=[message])))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
