"""Read-only recognition of previous releases and verified local section receipts."""
from contextlib import closing
import json
from pathlib import Path
import re
from uuid import UUID

import sections
from plan import ALL_LOCAL, check, local_project

NAME = "codex-chat-organizer"
LOG = "managed-sections.jsonl"
LEGACY = "## 本机 Codex 新对话整理"


def previous_version(skill, current):
    manifest = skill / "SKILL.md"
    if not manifest.exists():
        check(not skill.exists() or not any(skill.iterdir()), "已有目录缺少技能标识，未覆盖")
        return None
    text = manifest.read_text(encoding="utf-8-sig")
    parts = text.split("---\n", 2)
    check(len(parts) == 3 and not parts[0] and
          re.findall(r"(?m)^name:[ \t]*(.+)$", parts[1]) == [NAME], "目标目录不是已知的整理技能")
    version = re.findall(r"(?m)^[ \t]*version:[ \t]*(.*)$", parts[1])
    if not version:
        check("# 本机对话整理" in parts[2] and "首轮" in text and "未归档" in text
              and "--managed" not in text, "无法确认无版本号的旧技能")
        if "scripts/sections.py" not in text:
            return "1.0.0"
        return "3.0.0" if "codex_delegation/input" in text else "2.0.0"
    value = version[0].strip().strip("'\"")
    check(len(version) == 1 and value in ("4.0.0", "4.0.1", "4.0.2", "4.1.0", "4.2.0", "4.3.0", "4.3.1", "4.4.0", current),
          "未知或更新的版本，已阻止覆盖")
    return value


def rule_parts(text, begin, end):
    """Identify a single installer block or a known user-level legacy section."""
    check(text.count(begin) == text.count(end) <= 1, "全局规则标记冲突，保留原文")
    before, block, after, kind = text, "", "", "new"
    if begin in text:
        before, _, rest = text.partition(begin)
        block, marker, after = rest.partition(end)
        check(marker and "## 本机 Codex 对话自动整理" in block and NAME in block
              and "--all-local" in block and "--managed" in block, "安装器规则不完整，保留原文")
        kind = "managed"
    else:
        legacy = re.search(r"(?ms)^## 本机 Codex 新对话整理[ \t]*\r?$(.*?)(?=^#{1,2} |\Z)", text)
        if legacy:
            before, block, after = text[:legacy.start()], legacy.group(), text[legacy.end():]
            check(all(x in block for x in (NAME, "CODEX_THREAD_ID", "list_threads", "首轮", "未归档")),
                  "无法确认旧版整理规则，保留原文")
            kind = "global" if "--all-local" in block else "legacy"
            if kind == "legacy":
                lines = [s for s in block.splitlines()[1:] if s.strip()]
                check(lines and lines[-1].endswith("不创建定时任务或额外对话。") and
                      all(s.startswith(("仅在本机 Codex", "本机 Codex 桌面端", "有两个有效入口",
                                        "已授权仅为本机", "本机所有项目", "本机 ", "每次规划",
                                        "只让当前普通对话", "使用本机", "本机项目")) for s in lines),
                      "旧段落含有自定义内容，保留原文")
    check(not any(x in before + after for x in (NAME, LEGACY, "## 本机 Codex 对话自动整理",
                                                "scripts/sections.py --all-local")),
          "整理规则存在多份或不完整，保留原文")
    return kind, before, block, after


def registry_path(block):
    matches = re.findall(r"""--managed[ \t]+(["'])([^"'\r\n]+managed-sections\.jsonl)\1""", block)
    paths = {Path(match[1]) for match in matches}
    if "--managed" not in block:
        check("--all-local" not in block and LOG not in block, "旧登记表位置不明")
        return None
    check(len(paths) == 1 and len(matches) == block.count("--managed"), "旧登记表位置不唯一")
    return paths.pop()


def read_registry(path, skill, root):
    check(path.is_absolute() and path.name == LOG and not path.drive.startswith("\\\\")
          and not path.is_symlink() and not path.resolve().drive.startswith("\\\\")
          and not path.resolve().is_relative_to(skill.resolve())
          and not path.resolve().is_relative_to(root), "登记表必须独立保存在本机")
    raw = path.read_bytes() if path.exists() else None
    receipts, hosts, project = {}, {}, None
    for line in (raw or b"").decode("utf-8-sig").splitlines():
        item = json.loads(line)
        check(isinstance(item, dict) and set(item) == {"projectId", "name", "sectionId", "hostSectionId"}
              and all(isinstance(s, str) for s in item.values()), "登记表格式不兼容")
        sid, host = item["sectionId"], item["hostSectionId"]
        project = project or item["projectId"]
        check((local_project(project) or project == ALL_LOCAL) and project == item["projectId"]
              and sections.category(item["name"], project) and str(UUID(sid)) == sid
              and str(UUID(host)) == host and receipts.setdefault(sid, item) == item
              and hosts.setdefault(host, sid) == sid, "原分组登记信息冲突")
    return raw, project, receipts


def verified_receipts(home, source, project, known):
    """Promote only groups with matching native IDs, names and local ownership."""
    with closing(sections.connect(home / ".codex-global-state.sqlite")) as ui, \
            closing(sections.connect(home / "state_5.sqlite")) as state:
        groups, order, local, _, _, _, scope = sections.snapshot(ui, state, project, {})
        def archived(host, item):
            return sections.archived_reference(ui, state, scope, project, host, item)
        effective, _, records = sections.managed_sections(source, project, groups, local, state, archived)
        check(records == known, "旧登记表已变化，请重新检查")
        for sid, visible in effective.items():
            item = records[sid]
            host = item["hostSectionId"]
            if order.count("custom:" + sid) != 1 or sum(g["id"] == sid for g in groups) != 1:
                continue
            ids = [r[0] for r in state.execute(
                "SELECT id FROM threads WHERE thread_section_id=? AND archived IS NOT 1", (host,))]
            if not ids or len(ids) != len(visible) or not all(sections.in_project(ui, t, project) for t in ids):
                continue
            _, _, _, members, _, aliases, _ = sections.snapshot(ui, state, project, ids)
            if [t for _, t in sorted(members.get(host, []))] == [aliases.get(k) for k in visible]:
                yield dict(item, projectId=ALL_LOCAL)


def plan_registry(home, skill, root, block):
    dest = home / NAME / "global" / LOG
    source = registry_path(block)
    legacy = home / NAME / LOG
    if source is None:
        check(not (legacy.is_file() and dest.is_file()), "存在两份登记表，不能确定使用哪份")
        source = legacy if legacy.is_file() else dest
    elif not source.is_absolute() or source.drive.startswith("\\\\"):
        raise ValueError("原登记表必须是本机绝对路径")
    raw, project, receipts = read_registry(source, skill, root)
    check(raw is not None or "--managed" not in block, "原登记表缺失，未新建替代表")
    if project in (None, ALL_LOCAL):
        if source != dest and "--all-local" not in block:
            check(not dest.exists(), "原登记表与全局登记表冲突，未合并")
        return source, raw, None, {"retained": len(receipts), "migrated": 0}
    check("--all-local" not in block and source != dest and not dest.exists(),
          "项目登记表与全局配置冲突，未合并")
    read_registry(dest, skill, root)
    promoted = list(verified_receipts(home, source, project, receipts))
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in promoted).encode("utf-8")
    return dest, None, (source, raw, payload), {"retained": 0, "migrated": len(promoted),
                                                "notImported": len(receipts) - len(promoted)}
