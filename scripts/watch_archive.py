"""Per-user Windows archive notification listener. Never edits the Codex databases."""
import argparse
from contextlib import closing, contextmanager
import ctypes as ct
from ctypes import wintypes as wt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from uuid import UUID

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sections
from plan import check

VERSION = "4.5.1"
HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
CLI = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "Programs/OpenAI/Codex/bin/codex.exe"
PS = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/native/powershell/pwsh.exe"
STATE = HOME / "state_5.sqlite"
UI = HOME / ".codex-global-state.sqlite"
MUTEX = r"Local\CodexOrganizerArchive_" + os.environ.get("USERNAME", "user")
EVENTS = HOME / "archived_sessions"


def listener_build(directory):
    """Identify the listener and its local runtime dependencies, even within one release."""
    digest = hashlib.sha256()
    for name in ("watch_archive.py", "sections.py", "plan.py", "remove_empty_section.ps1", "desktop.py", "update.py"):
        digest.update(hashlib.sha256((directory / name).read_bytes()).digest())
    return digest.hexdigest()


@contextmanager
def child(args, timeout):
    # No desktop executor, parent bindings or session-specific credentials.
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP", "HOMEDRIVE",
        "HOMEPATH", "USERNAME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
        "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMSPEC", "SYSTEMDRIVE"}}
    # Keep the CLI, local planner and Windows notification handle on one profile.
    env["CODEX_HOME"] = str(HOME)
    p = subprocess.Popen(args, env=env, cwd=Path.home(), stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.CREATE_NO_WINDOW)
    timer = threading.Timer(timeout, p.kill)
    timer.start()
    try:
        yield p
    finally:
        timer.cancel()
        try:
            p.stdin.close()
            p.wait(2)
        except (OSError, subprocess.TimeoutExpired):
            p.kill()
            p.wait()
        p.stdout.close()


class LocalServer:
    methods = ("initialize", "thread/list", "threadSection/list")

    def __init__(self, proc):
        self.proc = proc
        self.seq = 0
        self.call("initialize", {"clientInfo": {"name": "local_sidebar_cleanup",
                                               "version": VERSION},
                                 "capabilities": {"experimentalApi": True}})
        self.send({"method": "initialized", "params": {}})

    def send(self, obj):
        self.proc.stdin.write((json.dumps(obj) + "\n").encode())
        self.proc.stdin.flush()

    def call(self, method, params):
        check(method in self.methods, "method")
        self.seq += 1
        self.send({"method": method, "params": params, "id": self.seq})
        for line in self.proc.stdout:
            msg = json.loads(line)
            if msg.get("id") == self.seq and "method" not in msg:
                check("result" in msg and "error" not in msg, "rpc")
                return msg["result"]
        raise RuntimeError("local server closed")

    def pages(self, method, **params):
        seen, ids = set(), set()
        while True:
            page = self.call(method, dict(params, limit=50))
            for row in page["data"]:
                key = row["id"]
                check(key not in ids and str(UUID(key)) == key, "duplicate or invalid ID")
                ids.add(key)
                yield row
            cursor = page.get("nextCursor")
            if not cursor:
                return
            check(isinstance(cursor, str) and cursor not in seen, "cursor")
            seen.add(cursor)
            params["cursor"] = cursor


PREFIX = re.compile(r"^【([^【】\r\n]+)】")
# No bodies, paths or account data in the daily index.
def daily_index():
    items = {}
    with closing(sections.connect(STATE)) as db, closing(sections.connect(UI)) as ui:
        for tid, created, name, title, sid, pin, pos in db.execute("""
             SELECT id,created_at,substr(name,1,256),substr(title,1,256),
                    thread_section_id,is_pinned,section_position
             FROM threads WHERE archived=0 AND source IN ('vscode','cli','mcp','appServer','app_server')
             AND attached_thread_parent_id IS NULL AND agent_role IS NULL
             AND (thread_source='user' OR thread_source IS NULL)
             ORDER BY created_at DESC,id"""):
            raw = ui.execute("""SELECT json_extract(value, ?) FROM settings
                        WHERE scope='global' AND key='thread-project-assignments'""",
                             ('$."' + tid + '"',)).fetchone()
            project = json.loads(raw[0] or "{}").get("projectId") if raw else None
            text = (name or title or "").strip()
            if not sections.in_project(ui, tid, sections.ALL_LOCAL):
                # Retain only classified legacy members for full validation by preview().
                # They can never enter proposals() as unclassified rename candidates.
                if (not PREFIX.match(text) or pin or type(pos) is not int
                        or not sections.missing_member_host(ui, db, tid, project, sid)):
                    continue
            items[tid] = (text, project, created, sid, pin, pos)
    return items


def daily_plan(index, registry):
    rows = []
    for tid, (title, project, created, *_) in index.items():
        match = PREFIX.match(title)
        if match:
            rows.append(dict(id=tid, tag=match[1], projectId=project, createdAt=created,
                             hostId="local", kind="codex"))
    return sections.preview({"rows": rows}, registry, all_local=True)


def daily_sidebar_needed(registry):
    # No conversation turn is started for desktop-only operations. Re-evaluate
    # the current plan before asking an already active desktop turn to assist.
    from desktop import daily_file, daily_config
    path = daily_file(HOME).with_name("daily-status.json")
    if not path.is_file() or path.is_symlink():
        return False
    try:
        status = json.loads(path.read_bytes())
        if status.get("sidebar") and status.get("key") == daily_config(HOME).get("key"):
            plan = daily_plan(daily_index(), registry)
            return bool(plan.get("groups") or plan.get("reorder") or plan.get("promote"))
    except Exception:
        pass
    return False


def proposals(index):
    """Only add a prefix when the local rules identify one clear category."""
    direct = {}
    for tid, (title, *_) in index.items():
        if title.startswith("【") or re.search(
                r"[@/\\:=#\r\n]|[0-9]{6}|[a-z0-9_-]{18}|(?:密[码钥]|证件|账号|客户|隐私|"
                r"令牌|地址|电话|订单|邮箱|私钥|token|password|secret|api.?key|https?)", title, re.I):
            continue
        proposal = sections.suggest(title)
        if proposal["action"] == "suggest":
            direct[tid] = proposal["title"]
    return direct


class DailyServer(LocalServer):
    methods = LocalServer.methods + ("thread/name/set", "thread/section/move")

    def verify(self, index, tid):
        rows = {t["id"]: t for t in self.pages("thread/list", archived=False,
                                                modelProviders=[], useStateDbOnly=True)}
        t = rows.get(tid)
        title, project, created, sid, _, _ = index[tid]
        check(t and set(index).issubset(rows) and t.get("createdAt") == created
              and t.get("projectId") in (None, project)
              and (t.get("section") or {}).get("id") == sid
              and (not t.get("name") or t["name"].strip() == title), "changed")
        check(daily_index() == index, "concurrent change")


def daily_work(registry, status, authorized):
    index = daily_index()
    direct = proposals(index)
    unresolved = sum(not PREFIX.match(item[0]) for item in index.values()) - len(direct)
    status.update(scanned=len(index), local=len(direct), ambiguous=unresolved)
    # Use the local app server only when the plan calls for an actual change.
    plan = daily_plan(index, registry)
    if direct:
        with child([str(CLI), "app-server", "--stdio"], 75) as proc:
            server = DailyServer(proc)
            for tid, name in direct.items():
                if not authorized():
                    return
                old = index[tid]
                check(not PREFIX.match(old[0]) and PREFIX.match(name), "prefix")
                server.verify(index, tid)
                server.call("thread/name/set", dict(threadId=tid, name=name))
                index[tid] = (name, *old[1:])
                server.verify(index, tid)
                status["renamed"] += 1
        plan = daily_plan(index, registry)
    # Native app-server can move to a verified existing host section. A new
    # desktop section and its global order need desktop-only, dual-ID tools.
    if sections.brief(plan)["action"] in ("move", "promote"):
        with child([str(CLI), "app-server", "--stdio"], 65) as proc:
            server = DailyServer(proc)
            for _ in range(len(index) + 1):
                step = sections.brief(plan)
                if step["action"] not in ("move", "promote") or not authorized():
                    break
                promoting = step["action"] == "promote"
                tid = step["threadIds"][0] if promoting else step["threadId"]
                before = step["threadIds"][1] if promoting else step.get("beforeThreadId")
                receipt, = [json.loads(line) for line in registry.read_text("utf-8-sig").splitlines()
                            if json.loads(line)["sectionId"] == step["sectionId"]]
                host = receipt["hostSectionId"]
                check(index[tid][3] == (host if promoting else None) and not index[tid][4]
                      and (not before or index[before][3] == host), "placement")
                matched = [g for g in server.pages("threadSection/list") if g["id"] == host]
                check(len(matched) == 1 and matched[0]["name"] == receipt["name"], "section")
                server.verify(index, tid)
                check(sections.brief(daily_plan(index, registry)) == step, "changed")
                args = dict(threadId=tid, sectionId=host)
                if before:
                    args["beforeThreadId"] = before
                server.call("thread/section/move", args)
                after = daily_index()
                check(after.keys() == index.keys() and after[tid][3] == host and
                      all(after[k][:3] == v[:3] and after[k][4] == v[4] and
                          (k == tid or after[k][3] == v[3]) for k, v in index.items()), "verify")
                def order(items):
                    return sorted((k for k, v in items.items() if v[3] == host), key=lambda k: items[k][5])
                wanted = [k for k in order(index) if k != tid]
                wanted.insert(wanted.index(before) if before else len(wanted), tid)
                check(order(after) == wanted, "order")
                server.verify(after, tid)
                status["moves"] += 1
                index = after
                plan = daily_plan(index, registry)
    if plan.get("cleanup") and authorized():
        status["cleanup"], status["removed"] = sweep(registry)
    status["sidebar"] = bool(plan.get("groups") or plan.get("reorder") or plan.get("promote"))
    status["state"] = ("desktop_pending" if status["sidebar"] else
                       "handled" if direct or status["moves"] or plan.get("cleanup") else
                       "unresolved" if unresolved else "clear")


def candidates(server, registry):
    hosts = {g["id"]: g["name"] for g in server.pages("threadSection/list")
             if g.get("appearance") is None and g["name"] != "Pinned"}
    rows = []
    with closing(sections.connect(UI)) as ui:
        for item in server.pages("thread/list", archived=False, useStateDbOnly=True):
            if item.get("section"):
                hosts.pop(item["section"]["id"], None)
            name = (item.get("name") or "").lstrip()
            match = re.match(r"^【([^【】\r\n]+)】", name)
            if not match:
                continue
            tid = item["id"]
            # Desktop project assignments may be absent from standalone app-server.
            # preview() validates this value and explicit projectless markers again.
            raw = ui.execute("""SELECT json_extract(value, ?) FROM settings
                        WHERE scope='global' AND key='thread-project-assignments'""",
                             ('$."' + tid + '"',)).fetchone()
            project = json.loads(raw[0] or "{}").get("projectId") if raw else None
            check(item.get("projectId") in (None, project), "conflicting project")
            rows.append(dict(id=tid, kind="codex", hostId="local", projectId=project,
                             createdAt=item["createdAt"], tag=match[1]))
            # Even a not-yet-grouped or pinned thread of this category protects it.
            hosts = {h: n for h, n in hosts.items() if n != match[1]}
    plan = sections.preview({"rows": rows}, registry, all_local=True, cleanup_only=True)
    found = set()
    for line in registry.read_text(encoding="utf-8-sig").splitlines():
        r = json.loads(line)
        sid, host, name = r["sectionId"], r["hostSectionId"], r["name"]
        if sid in plan["cleanup"] and hosts.get(host) == name:
            found.add((sid, host, name))
    return found


def gone(pair):
    sid, host, _ = pair
    with closing(sections.connect(STATE)) as state, closing(sections.connect(UI)) as ui:
        if state.execute("SELECT 1 FROM thread_sections WHERE id=?", (host,)).fetchone():
            return False
        rows = ui.execute("""SELECT j.value FROM settings s,json_each(s.value) j
             WHERE s.key='sidebar-custom-sections-v3' AND EXISTS
             (SELECT 1 FROM json_each(j.value,'$.appServerMigratedHostIds') WHERE value='local')""").fetchall()
        return len(rows) == 1 and sid not in rows[0][0] and host not in rows[0][0]


def remove(server, registry, pair):
    # UI Automation is scoped to the exact Codex sidebar menu. No mouse or keys.
    ps = PS if PS.is_file() else Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    with child([str(ps), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                "-File", str(HERE / "remove_empty_section.ps1")], 12) as action:
        action.stdin.write((json.dumps(pair[2]) + "\n").encode("ascii"))
        action.stdin.flush()
        step = action.stdout.readline().removeprefix(b"\xef\xbb\xbf").strip()
        if step != b"READY":
            if re.fullmatch(rb"SKIPPED_\d+", step):
                return step.decode("ascii").lower()
            return "busy" if step == b"BUSY" else "ui_unavailable"
        ok = pair in candidates(server, registry)
        action.stdin.write(b"REMOVE\n" if ok else b"CANCEL\n")
        action.stdin.flush()
        if not ok:
            return "changed"
        if action.stdout.readline().strip() != b"INVOKED":
            return "safety_stop"
    for delay in (0.15, 0.4, 0.9, 1.5):
        time.sleep(delay)
        if gone(pair):
            check(all(g["id"] != pair[1] for g in server.pages("threadSection/list")), "verify")
            return "removed"
    return "unconfirmed"


def sweep(registry):
    if not sections.probe_empty(registry):
        return "clear", 0
    count = 0
    with child([str(CLI), "app-server", "--stdio"], 60) as proc:
        server = LocalServer(proc)
        while True:
            ready = candidates(server, registry)
            if not ready:
                return ("removed" if count else "protected"), count
            result = remove(server, registry, min(ready))
            if result != "removed":
                return result, count
            count += 1


kernel = ct.WinDLL("kernel32", use_last_error=True)
first = kernel.FindFirstChangeNotificationW
first.argtypes, first.restype = [wt.LPCWSTR, wt.BOOL, wt.DWORD], wt.HANDLE
next_event = kernel.FindNextChangeNotification
next_event.argtypes, next_event.restype = [wt.HANDLE], wt.BOOL
end = kernel.FindCloseChangeNotification
end.argtypes, end.restype = [wt.HANDLE], wt.BOOL
create_event = kernel.CreateEventW
create_event.argtypes, create_event.restype = [ct.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR], wt.HANDLE
wait_events = kernel.WaitForMultipleObjects
wait_events.argtypes = [wt.DWORD, ct.POINTER(wt.HANDLE), wt.BOOL, wt.DWORD]
wait_events.restype = wt.DWORD
mutex = kernel.CreateMutexW
mutex.argtypes, mutex.restype = [ct.c_void_p, wt.BOOL, wt.LPCWSTR], wt.HANDLE
kernel.CloseHandle.argtypes = [wt.HANDLE]


def listen(directory, registry, report, *, once=False):
    # Listen for file renames/additions, not file contents or database writes.
    signal = first(str(directory), True, 0x01 | 0x02)
    if signal in (None, ct.c_void_p(-1).value):
        raise ct.WinError(ct.get_last_error())
    # A verified installer may request exit between sweeps, never mid-cleanup.
    stop = create_event(None, True, False, rf"Local\CodexOrganizerStop_{os.getpid()}")
    if not stop:
        end(signal)
        raise ct.WinError(ct.get_last_error())
    try:
        handles = (wt.HANDLE * 2)(stop, signal)
        report("listening", 0)
        # A just-installed listener must leave the existing sidebar untouched.
        startup = not once and os.environ.get("CCO_WAIT_FOR_ARCHIVE") != "1"
        from desktop import OpeningCheck, DailyCheck
        opening = OpeningCheck(HOME)
        daily = DailyCheck(HOME, registry)
        while True:
            if not once:
                daily.poll()
            if not startup:
                event = wait_events(2, handles, False, 0xffffffff if once else 5000)
                if event == 258:  # WAIT_TIMEOUT, independent of archive notifications
                    opening.poll()
                    continue
                if event == 0:
                    return
                if event != 1 or not next_event(signal):
                    raise ct.WinError(ct.get_last_error())
            if wait_events(1, handles, False, 1000 if startup else 650) == 0:
                return
            try:
                status, count = sweep(registry)
                # One bounded grace period for a UI transition or archive commit.
                if not once and status in ("busy", "ui_unavailable", "protected", "clear"):
                    if wait_events(1, handles, False, 6000 if startup else 2500) == 0:
                        return
                    if status != "clear" or sections.probe_empty(registry):
                        retry, extra = sweep(registry)
                        status, count = retry, count + extra
                report(status, count)
            except Exception as exc:
                report("skipped_" + type(exc).__name__, 0)
            if once:
                return
            startup = False
    finally:
        kernel.CloseHandle(stop)
        end(signal)


def main():
    global HOME, STATE, UI, EVENTS
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--managed", required=True, type=Path)
    parser.add_argument("--codex-home", type=Path, help="Pin the local profile across Windows logins")
    args = parser.parse_args()
    registry = args.managed
    if args.codex_home is not None:
        check(args.codex_home.is_absolute() and args.codex_home.is_dir(), "local Codex home")
        HOME = args.codex_home
        os.environ["CODEX_HOME"] = str(HOME)
        STATE, UI, EVENTS = HOME / "state_5.sqlite", HOME / ".codex-global-state.sqlite", HOME / "archived_sessions"
    check(registry.is_absolute() and registry.name == "managed-sections.jsonl", "registry")
    lock = mutex(None, False, MUTEX)
    if not lock or ct.get_last_error() == 183:
        return

    build = listener_build(HERE)

    def report(status, count):
        # Do not log paths, group IDs, titles or content.
        status_file = registry.with_name("archive-watch-status.json")
        try:
            status_file.write_text(json.dumps(dict(version=VERSION, pid=os.getpid(), time=int(time.time()),
                                                  build=build, stopProtocol=1, state=status, removed=count)),
                                   encoding="utf-8")
        except OSError:
            pass

    try:
        check(HOME.is_absolute() and HOME.is_dir(), "local Codex home")
        if not EVENTS.is_dir():
            # Codex may not have created its archive directory yet on a new profile.
            EVENTS.mkdir(exist_ok=True)
        listen(EVENTS, registry, report)
    except (OSError, ValueError) as exc:
        report("startup_failed_" + type(exc).__name__, 0)
        raise
    finally:
        kernel.CloseHandle(lock)


if __name__ == "__main__":
    main()
