"""Preview local Codex sections. Only --record-created appends a local receipt."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

from plan import ALL_LOCAL, PlanError, check, local_project, parse


TAGS = ("AI", "视频", "C4D", "建模", "学习", "文件", "小说", "网站")


def connect(path):
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def in_project(ui, tid, project):
    values = dict(ui.execute("""
        SELECT key, json_extract(value, ?) FROM settings WHERE scope='global'
        AND key IN ('thread-project-assignments','thread-project-membership-host-ids')
    """, ('$."' + tid + '"',)))
    assignment = values.get("thread-project-assignments")
    host = values.get("thread-project-membership-host-ids")
    projectless = ui.execute("""
        SELECT 1 FROM settings s, json_each(s.value) j
        WHERE s.scope='global' AND s.key='projectless-thread-ids'
          AND json_type(s.value)='array' AND j.value=? LIMIT 1
    """, (tid,)).fetchone()
    if projectless:
        # A missing assignment alone is not evidence of a projectless conversation.
        return (project in (None, ALL_LOCAL) and len(values) == 2
                and assignment is None and host in (None, "local"))
    assigned = json.loads(assignment or "{}")
    actual = assigned.get("projectId")
    return (assigned.get("projectKind") == "local" and host == "local"
            and local_project(actual) and (actual == project or project == ALL_LOCAL))


def missing_member_host(ui, state, tid, expected, sid):
    """Only an absent host key on a local, already grouped member is eligible."""
    if not sid or not local_project(expected):
        return False
    path = '$."' + tid + '"'
    fields = ui.execute("""
        SELECT key, json_type(value), json_type(value, ?), json_extract(value, ?)
        FROM settings WHERE scope='global'
        AND key IN ('thread-project-assignments','thread-project-membership-host-ids')
    """, (path, path)).fetchall()
    values = {key: (root, kind, raw) for key, root, kind, raw in fields}
    if len(fields) != 2 or values.get("thread-project-membership-host-ids") != ("object", None, None):
        return False
    assignment = values.get("thread-project-assignments")
    if not assignment or assignment[:2] != ("object", "object"):
        return False
    item = json.loads(assignment[2])
    if item.get("projectKind") != "local" or item.get("projectId") != expected:
        return False
    if ui.execute("""SELECT 1 FROM settings s, json_each(s.value) j
                     WHERE s.scope='global' AND s.key='projectless-thread-ids'
                     AND j.value=? LIMIT 1""", (tid,)).fetchone():
        return False
    native = state.execute("""SELECT project_id FROM threads WHERE id=? AND archived=0
                              AND thread_section_id=? AND is_pinned=0""", (tid, sid)).fetchone()
    return bool(native and native[0] in (None, expected))


def check_member_keys(ui, scope, groups, sid, tid, keys):
    """Require one visible local reference and unambiguous desktop aliases."""
    for key in keys:
        bindings = ui.execute("""SELECT a.value FROM settings s, json_each(s.value) a
            WHERE s.scope=? AND s.key='client-thread-bindings-v1' AND a.key=?""",
                              (scope, key)).fetchall()
        check(bindings == ([] if key == tid else [(tid,)]), "对话别名不唯一")
    refs = {"codex:thread:local:" + key for key in keys}
    owners = [(g.get("hostSectionIds") or {}).get("local")
              for g in groups for item in g["itemKeys"] if item in refs]
    check(owners == [sid], "无法唯一确认旧成员的分组")


def archived_reference(ui, state, scope, project, host, item):
    """Only a positively identified, local archived chat can be skipped."""
    prefix = "codex:thread:local:"
    if not isinstance(item, str) or not item.startswith(prefix):
        return False
    tid = item[len(prefix):]
    bindings = ui.execute("""
        SELECT a.value FROM settings s, json_each(s.value) a
        WHERE s.scope=? AND s.key='client-thread-bindings-v1' AND a.key=?
    """, (scope, tid)).fetchall()
    if tid.startswith("client-new-thread:") and len(bindings) == 1:
        tid = bindings[0][0]
    elif bindings:
        return False
    if not isinstance(tid, str) or not re.fullmatch(
            r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", tid):
        return False
    return bool(state.execute("""
        SELECT 1 FROM threads WHERE id=? AND archived=1
        AND (thread_section_id=? OR thread_section_id IS NULL)
    """, (tid, host)).fetchone()) and in_project(ui, tid, project)


def snapshot(ui, state, project, rows, projects=None, frozen=None):
    profiles = ui.execute("""
        SELECT s.scope, j.value FROM settings s, json_each(s.value) j
        WHERE s.key='sidebar-custom-sections-v3'
          AND EXISTS (SELECT 1 FROM json_each(j.value,'$.appServerMigratedHostIds')
                      WHERE value='local')
    """).fetchall()
    check(len(profiles) == 1, "无法唯一确定本机分区")
    scope, raw = profiles[0]
    data = json.loads(raw)
    groups = data["sections"]
    check(isinstance(groups, list), "分区格式不兼容")
    pinned = ui.execute("""
        SELECT value FROM settings WHERE scope=? AND key='unified-sidebar-pinned-order-v1'
    """, (scope,)).fetchone()
    check(pinned and isinstance(json.loads(pinned[0]), list), "未确认置顶信息")
    pins = [p[0] for p in ui.execute("""
        SELECT value FROM settings WHERE scope IN (?, 'global')
        AND key IN ('unified-sidebar-pinned-order-v1','pinned-thread-ids')
    """, (scope,))]
    aliases = {}
    local = dict(state.execute("SELECT id, name FROM thread_sections"))
    members, free = {}, set()
    for tid in rows:
        expected = projects[tid] if project == ALL_LOCAL else project
        confirmed = in_project(ui, tid, expected)
        row = state.execute("""
            SELECT thread_section_id, is_pinned, section_position
            FROM threads WHERE id=? AND archived=0
        """, (tid,)).fetchone()
        check(row, "目标已不在本机未归档列表")
        sid, pin, pos = row
        keys = [tid] + [x[0] for x in ui.execute("""
            SELECT a.key FROM settings s, json_each(s.value) a
            WHERE s.scope=? AND s.key='client-thread-bindings-v1' AND a.value=?
        """, (scope, tid))]
        pinned = pin or local.get(sid) == "Pinned" or any(k in p for p in pins for k in keys)
        if not confirmed:
            check(frozen is not None and project == ALL_LOCAL and not pinned and type(pos) is int
                  and missing_member_host(ui, state, tid, expected, sid),
                  "项目归属或无项目标记尚未核实")
            frozen.add(sid)
        if pinned:
            continue
        for k in keys:
            key = "codex:thread:local:" + k
            check(key not in aliases, "对话别名冲突")
            aliases[key] = tid
        if sid is None:
            if not any(k in raw for k in keys):
                free.add(tid)
        elif isinstance(pos, int):
            members.setdefault(sid, []).append((pos, tid))
    if frozen:
        by_thread = {}
        for key, tid in aliases.items():
            by_thread.setdefault(tid, []).append(key.removeprefix("codex:thread:local:"))
        for sid in frozen:
            group = members[sid]
            check(len({pos for pos, _ in group}) == len(group), "受保护组的成员位置不唯一")
            for _, tid in group:
                check_member_keys(ui, scope, groups, sid, tid, by_thread[tid])
    return groups, data["sectionOrder"], local, members, free, aliases, scope


def category(name, project):
    if project == ALL_LOCAL:
        return re.fullmatch(r"[一-鿿A-Za-z0-9][一-鿿A-Za-z0-9_+#. -]{0,23}", name.strip()) and name == name.strip()
    return re.fullmatch(r"AI|C4D|[一-鿿]{2}", name)


def managed_sections(path, project, groups, local, state, is_archived):
    """Match both native IDs. Never infer ownership from a display name."""
    check(path.is_absolute() and path.name == "managed-sections.jsonl"
          and path.is_file() and not path.is_symlink(),
          "缺少本机分组登记表")
    receipts = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        entry = json.loads(line)
        sid = entry["sectionId"]
        check(entry["projectId"] == project and receipts.get(sid, entry) == entry,
              "分组登记项目或标识冲突")
        receipts[sid] = entry
    effective, empty = {}, set()
    for g in groups:
        sid, name = g["id"], g["name"]
        host = (g.get("hostSectionIds") or {}).get("local")
        if (not host or g["hostSectionIds"] != {"local": host} or local.get(host) != name
                or sum((x.get("hostSectionIds") or {}).get("local") == host for x in groups) != 1
                or receipts.get(sid) != dict(projectId=project, sectionId=sid,
                                              hostSectionId=host, name=name)
                or not category(name, project)
                or sum(x["name"].strip().casefold() == name.casefold() for x in groups) != 1
                or sum(n.strip().casefold() == name.casefold() for n in local.values()) != 1):
            continue
        # Never edit the snapshot. Cleanup and same-name reuse must see the same active items.
        check(isinstance(g["itemKeys"], list), "分组成员格式不兼容")
        effective[sid] = [k for k in g["itemKeys"] if not is_archived(host, k)]
        # Also protect active members absent from the UI or the classified input.
        if (not effective[sid] and g.get("appearance") is None
                and set(g) <= {"id", "name", "hostSectionIds", "itemKeys", "appearance"}
                and not state.execute("SELECT 1 FROM threads WHERE thread_section_id=? AND archived IS NOT 1 LIMIT 1",
                                      (host,)).fetchone()):
            empty.add(sid)
    return effective, empty, receipts


def latest_first(actual, verified, rows, focus, protected=()):
    slots = [sid for sid in actual if verified.get(sid)]
    pairs = [(sid, tid) for sid in slots for tid in verified[sid]]
    if not pairs:
        return None, []
    sid, tid = max(pairs, key=lambda pair: rows[pair[1]][1])
    if sid in protected or (focus and tid != focus):
        return None, []
    current = verified[sid]
    if current[0] != tid:
        return dict(sectionId=sid, threadIds=[tid] + [t for t in current if t != tid]), []
    if slots[0] == sid:
        return None, []
    # Only promote the newest group. Keep all other groups in relative order.
    rotated = iter([sid] + [s for s in slots if s != sid])
    return None, [next(rotated) if s in slots else s for s in actual]


def probe_empty(registry):
    """Cheap wake-up hint only. Never return IDs or a deletion plan."""
    check(registry.is_absolute() and registry.name == "managed-sections.jsonl"
          and registry.is_file() and not registry.is_symlink(), "缺少本机分组登记表")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    with closing(connect(home / "state_5.sqlite")) as state:
        empty = {r[0] for r in state.execute("""
            SELECT g.id FROM thread_sections g WHERE NOT EXISTS (
                SELECT 1 FROM threads t WHERE t.thread_section_id=g.id AND t.archived IS NOT 1)
        """)}
    if not empty:
        return False
    if not any(json.loads(line)["hostSectionId"] in empty
               for line in registry.read_text(encoding="utf-8-sig").splitlines()):
        return False
    # Still a hint only. Stale receipts or manually customised groups need no model turn.
    with closing(connect(home / ".codex-global-state.sqlite")) as ui, \
            closing(connect(home / "state_5.sqlite")) as state:
        groups, _, local, _, _, _, scope = snapshot(ui, state, ALL_LOCAL, {})
        def archived(host, item):
            return archived_reference(ui, state, scope, ALL_LOCAL, host, item)
        _, confirmed, _ = managed_sections(registry, ALL_LOCAL, groups, local, state, archived)
        return bool(confirmed)


def preview(request, registry=None, record=False, *, all_local=False, cleanup_only=False):
    if cleanup_only:
        check(all_local and registry and not record and set(request) == {"rows"},
              "清理模式仅接受全局完整列表，不允许登记或首轮参数")
    fresh = request.pop("freshSection", None)
    check(not all_local or (registry and "orderSections" not in request),
          "全局模式需要本机全局登记表，不能指定固定组序")
    arrange = request.pop("orderSections", False) is True
    project, rows = parse(request, all_local=all_local)
    projects = {r["id"]: r["projectId"] for r in request["rows"]} if all_local else None
    check(not record or (registry and fresh), "登记需要本轮新建分组的标识")
    effective, empty, receipts = {}, set(), {}
    frozen = set()
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    with closing(connect(home / ".codex-global-state.sqlite")) as ui, \
            closing(connect(home / "state_5.sqlite")) as state:
        groups, order, local, members, free, aliases, scope = snapshot(
            ui, state, project, rows, projects, frozen if all_local and registry else None)
        # Never use an incomplete list to reorder a mixed-project section.
        incomplete = {sid for sid, count in state.execute("""
            SELECT thread_section_id, count(*) FROM threads
            WHERE thread_section_id IS NOT NULL AND archived IS NOT 1 GROUP BY thread_section_id
        """) if count != len(members.get(sid, []))}
        if registry:
            def is_archived(host, item):
                return item not in aliases and archived_reference(ui, state, scope, project, host, item)
            effective, empty, receipts = managed_sections(registry, project, groups, local, state, is_archived)
    # A degraded snapshot never authorizes section creation, registration or cleanup.
    if frozen:
        check(not fresh and not record, "存在受保护的旧记录，暂停新组登记")
    held = {}
    focus, lead = request.get("focus"), request.get("lead")
    if registry:
        lead = None
    result, blocked, ids, verified = [], [], [], {}
    tags = {tag for tag, _ in rows.values() if category(tag, project)}
    for tag in [t for t in TAGS if t in tags] + sorted(tags.difference(TAGS)):
        add = [t for t in free if rows[t][0] == tag and (not focus or t == focus)]
        matches = [g for g in groups if g["name"].strip().casefold() == tag.casefold()]
        sid, current = None, []
        if matches:
            g = matches[0]
            host = g.get("hostSectionIds") or {}
            key = host.get("local")
            current = [tid for _, tid in sorted(members.get(key, []))]
            visible = [aliases.get(k) for k in effective.get(g["id"], g["itemKeys"])]
            if (len(matches) != 1 or set(host) != {"local"} or local.get(key) != tag
                    or key in incomplete or g["name"] != tag or current != visible
                    or (registry and g["id"] != fresh and g["id"] not in effective)
                    or (not current and g["id"] != fresh and g["id"] not in empty)
                    or any(rows[t][0] != tag for t in current)):
                blocked.append(tag)
                continue
            sid = g["id"]
            if key in frozen:
                # The normal checks above must still prove both IDs and the entire member order.
                check(sid in effective and current, "旧记录所在分组未经登记")
                held[sid] = current
                if add:
                    blocked.append(tag)
                continue
            ids.append(sid)
            verified[sid] = current
        elif tag in local.values():
            blocked.append(tag)
            continue
        if not add:
            continue
        if frozen and sid is None:
            blocked.append(tag)
            continue
        def rank(t):
            return t != lead, -rows[t][1], t
        wanted = current.copy()
        for tid in sorted(add, key=rank):
            index = next((i for i, t in enumerate(wanted) if rank(tid) < rank(t)), len(wanted))
            wanted.insert(index, tid)
        result.append(dict(name=tag, sectionId=sid, add=sorted(add, key=rank),
                           current=current, desired=wanted))
    check(len(held) == len(frozen), "无法核实旧成员所在分组的完整性")
    actual = [s[7:] for s in order if s.startswith("custom:")]
    if registry:
        check(len(set(actual)) == len(actual) == len(groups)
              and set(actual) == {g["id"] for g in groups}, "分区顺序尚未同步")
        if record:
            check(len(verified.get(fresh, [])) == 1 and (not focus or focus in verified[fresh]),
                  "须先核实新组及入组成员")
            g = next(g for g in groups if g["id"] == fresh)
            entry = dict(projectId=project, sectionId=fresh,
                         hostSectionId=g["hostSectionIds"]["local"], name=g["name"])
            check(receipts.get(fresh, entry) == entry, "登记冲突")
            if fresh not in receipts:
                with registry.open("a+b") as f:
                    if f.tell():
                        f.seek(-1, os.SEEK_END)
                        if f.read(1) != b"\n":
                            f.write(b"\n")
                    f.write((json.dumps(entry) + "\n").encode("utf-8"))
            return dict(registered=fresh, groups=[], reorder=[])
        pending = {rows[tid][0] for tid in free}
        if all_local:
            # Pinned and already grouped conversations also protect a same-name empty group.
            pending.update(tag for tag, _ in rows.values())
        cleanup = [g["id"] for g in groups if not frozen and g["id"] in empty
                   and g["id"] != fresh and g["name"] not in pending]
        if cleanup_only:
            # Same-name pending chats still protect their own group.
            return dict(cleanup=cleanup, blocked=blocked)
        promote, reorder = None, []
        # Cleanup requires separate permission. It must not block ordering.
        if not result and not fresh:
            # A healthy group may move ahead of a held one. Never promote a held member or group.
            promote, reorder = latest_first(actual, {**verified, **held}, rows, focus, held)
        return dict(groups=result, verified=verified, blocked=blocked, reorder=reorder,
                    promote=promote, cleanup=cleanup if not result else [])
    reorder = ids if arrange and len(ids) == len(groups) and set(actual) == set(ids) and actual != ids else []
    return dict(groups=result, reorder=reorder, blocked=blocked, verified=verified)


TITLE_RULES = {
    "C4D": r"(?<![a-z0-9])(?:c4d|cinema\s*4d|redshift|lut)(?![a-z0-9])|影像插件",
    "视频": r"视频|短片|剪辑|分镜|调色|角色设定|视觉提示词|镜头设计|影视|动效|摄影|特效合成|达芬奇|premiere|nuke",
    "建模": r"blender|三维建模|3d\s*建模|低多边形|三维场景|场景搭建",
    "小说": r"小说|剧本|网文|世界观设定|人物对白|章节大纲",
    "AI": r"codex|chatgpt|openai|comfyui|(?<![a-z])(?:skill[s]?|mcp|llm)(?![a-z])|大模型|智能体|自动化|AI 工具",
    "网站": r"网站|网页|作品集|前端开发|后端开发|站点部署|next\.js|网页设计",
    "文件": r"文件整理|文件归档|文件查重|批量重命名|工作区整理|整理文件|资料迁移",
    "学习": r"知识学习|课程笔记|认知拓展|概念解析|学习笔记|知识点",
}


def suggest(title):
    """Only a proposal for a clear existing title. Never rewrite or infer from chat bodies."""
    check(isinstance(title, str), "标题格式错误")
    title = title.strip()
    if re.match(r"^【[^【】\r\n]+】", title):
        return {"action": "preserve"}
    if (not 4 <= len(title) <= 42 or not re.search("[一-鿿]", title)
            or re.search(r"[\x00-\x1f@/\\【】？?]|https?:|密码|证件|客户|令牌|账号|密钥|电话|邮箱|地址|订单|"
                         r"\d{6}|[A-Za-z0-9_-]{20}|^(帮我|请|能不能|我想|怎么|如何|你好|继续|新对话)", title, re.I)):
        return {"action": "review"}
    hits = [tag for tag, pattern in TITLE_RULES.items() if re.search(pattern, title, re.I)]
    if len(hits) != 1:
        return {"action": "review"}
    return dict(action="suggest", title="【" + hits[0] + "】" + title)


def brief(plan, fresh=None):
    """Expose one actionable step. Verification and sorting still use the complete plan."""
    if "registered" in plan:
        return {"registered": plan["registered"]}
    groups = plan.get("groups", [])
    if fresh:
        groups = [g for g in groups if g["sectionId"] == fresh]
        if not groups:
            return {"action": "verify_fresh"}
    for group in groups:
        tid = group["add"][0]
        sid = group["sectionId"]
        if not sid:
            return dict(action="create", name=group["name"], threadId=tid)
        action = dict(action="move", sectionId=sid, threadId=tid)
        tail = group["desired"][group["desired"].index(tid) + 1:]
        before = next((x for x in tail if x in group["current"]), None)
        if before:
            action["beforeThreadId"] = before
        return action
    if plan.get("promote"):
        return dict(action="promote", **plan["promote"])
    if plan.get("reorder"):
        return dict(action="reorder", sectionIds=plan["reorder"])
    if plan.get("cleanup"):
        return dict(action="check_empty", sectionId=plan["cleanup"][0])
    if plan.get("blocked"):
        return dict(action="protected", count=len(plan["blocked"]))
    return {"action": "done"}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--managed", type=Path, help="Private local managed-sections.jsonl")
    cli.add_argument("--all-local", action="store_true", help="Group across local projects, including projectless chats")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--record-created", action="store_true", help="Record a verified new group")
    mode.add_argument("--probe-empty", action="store_true", help="Check whether a full local check is needed")
    mode.add_argument("--cleanup-only", action="store_true", help="Only check empty groups using full local history")
    mode.add_argument("--suggest", action="store_true", help="Classify one title locally without writing")
    mode.add_argument("--client", action="store_true", help="Export only the signed local history adapter")
    cli.add_argument("--brief", action="store_true", help="Show only the next verified step")
    args = cli.parse_args()
    try:
        if args.client:
            import update
            source = (update.ROOT / "references/sidebar.md").read_bytes()
            signed = update.verify((update.ROOT / "release.json").read_bytes())
            check(update.digest(source) == signed["files"]["references/sidebar.md"], "本机工具签名不匹配")
            code = source.decode("utf-8").split("<!-- cco-client -->")
            check(len(code) == 3, "本机工具不完整")
            js = code[1].strip()
            check(js.startswith("```js\n") and js.endswith("```"), "本机工具格式错误")
            print(json.dumps({"client": js[6:-3].strip()}))
            sys.exit(0)
        if args.brief and not args.managed and not args.suggest:
            import migration
            home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
            text = (home / "AGENTS.md").read_text(encoding="utf-8-sig")
            _, _, block, _ = migration.rule_parts(text, "<!-- codex-chat-organizer:begin -->",
                                                  "<!-- codex-chat-organizer:end -->")
            check("--all-local" in block, "未启用本机全局分组")
            args.managed = migration.registry_path(block)
        if args.suggest:
            item = json.loads(sys.stdin.buffer.read())
            check(set(item) == {"title"}, "只接受标题")
            print(json.dumps(suggest(item["title"])))
        elif args.probe_empty:
            check(args.all_local and args.managed, "预检需要全局登记表")
            answer = {"needsCheck": probe_empty(args.managed)}
            if sys.platform == "win32":
                from watch_archive import daily_sidebar_needed
                if daily_sidebar_needed(args.managed):
                    answer["needsSidebar"] = True
            print(json.dumps(answer))
        else:
            request = json.loads(sys.stdin.buffer.read())
            fresh = request.get("freshSection")
            if args.brief:
                check(args.all_local and args.managed, "精简模式只用于已登记的全局分组")
            result = preview(request, args.managed, args.record_created,
                             all_local=args.all_local, cleanup_only=args.cleanup_only)
            print(json.dumps(brief(result, fresh) if args.brief else result))
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OSError, sqlite3.Error) as exc:
        msg = str(exc) if isinstance(exc, PlanError) else "无法核实本机分区，保留现状"
        print(json.dumps(dict(groups=[], reorder=[], warnings=[msg])))
        sys.exit(2)
