"""Notice a visible Codex desktop window without inspecting its contents."""
import ctypes as ct
from ctypes import wintypes as wt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

kernel = ct.WinDLL("kernel32", use_last_error=True)
user = ct.WinDLL("user32", use_last_error=True)
callback = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
user.EnumWindows.argtypes = [callback, wt.LPARAM]
user.IsWindowVisible.argtypes = [wt.HWND]
user.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
kernel.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel.OpenProcess.restype = wt.HANDLE
kernel.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD)]
kernel.GetProcessTimes.argtypes = [wt.HANDLE] + [ct.POINTER(wt.FILETIME)] * 4
kernel.CloseHandle.argtypes = [wt.HANDLE]


def desktop_session():
    seen, found = set(), []
    local = Path(os.environ["LOCALAPPDATA"]) / "Programs/OpenAI/Codex"
    packages = Path(os.environ["ProgramFiles"]) / "WindowsApps"

    @callback
    def visit(hwnd, _):
        if not user.IsWindowVisible(hwnd):
            return True
        pid = wt.DWORD()
        user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
        if not pid.value or pid.value in seen:
            return True
        seen.add(pid.value)
        handle = kernel.OpenProcess(0x1000, False, pid.value)
        if not handle:
            return True
        try:
            buf, size = ct.create_unicode_buffer(2048), wt.DWORD(2048)
            if not kernel.QueryFullProcessImageNameW(handle, 0, buf, ct.byref(size)):
                return True
            path = Path(buf.value)
            if path.name.lower() not in ("codex.exe", "chatgpt.exe"):
                return True
            if not (path.parent in (local, local / "app") or
                    (path.parent.parent.parent == packages and path.parent.name.lower() == "app"
                     and re.fullmatch(r"OpenAI\.Codex_[^\\/]+", path.parent.parent.name, re.I))):
                return True
            times = [wt.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *(ct.byref(f) for f in times)):
                return True
            token = f"{pid.value}:{times[0].dwHighDateTime}:{times[0].dwLowDateTime}"
            found.append(hashlib.sha256(token.encode()).hexdigest()[:24])
            return False
        finally:
            kernel.CloseHandle(handle)
    user.EnumWindows(visit, 0)
    return found[0] if found else None


class OpeningCheck:
    def __init__(self, home):
        self.home = home
        self.previous = None
        self.last_seen = 0
        self.worker = None

    def poll(self):
        if self.worker and self.worker.poll() is None:
            return
        try:
            token = desktop_session()
            if not token:
                if time.monotonic() - self.last_seen > 10:
                    self.previous = None
                return
            self.last_seen = time.monotonic()
            if self.previous == token:
                return
            flag = self.home / "codex-chat-organizer" / "disable-auto-update"
            if flag.exists():
                return
            # Skip the update worker on repeated opens while the cache is valid.
            try:
                status = json.loads(flag.with_name("update-status.json").read_bytes())
                manifest = Path(__file__).resolve().parent.parent / "release.json"
                if (isinstance(status, dict) and status.get("state") in ("current", "updated", "local_newer")
                        and type(status.get("time")) is int and 0 <= time.time() - status["time"] < 86400
                        and status.get("manifest") == hashlib.sha256(manifest.read_bytes()).hexdigest()):
                    self.previous = token
                    return
            except (OSError, ValueError):
                pass
            env = {k: v for k, v in os.environ.items() if k.upper() in {
                "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP", "HOMEDRIVE",
                "HOMEPATH", "USERNAME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
                "PROGRAMFILES", "PROGRAMFILES(X86)", "SYSTEMDRIVE", "COMSPEC", "HOME",
                "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"}}
            env["CODEX_HOME"] = str(self.home)
            # Never wait for this worker. An upgrade can request the listener's exit.
            self.worker = subprocess.Popen(
                [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).with_name("update.py")),
                 "--on-open", token], cwd=self.home, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                creationflags=subprocess.CREATE_NO_WINDOW)
            self.previous = token
        except (OSError, KeyError, ValueError):
            # Detection problems must never block archive notifications.
            return


# 13:00 UTC is 21:00 in Beijing. A single slot represents all overdue days.
def daily_slot(now):
    return int((now - 13 * 3600) // 86400)


def job_key(job):
    fields = ("id", "target_thread_id", "kind", "name", "rrule", "prompt", "notification_policy")
    return hashlib.sha256(json.dumps([job[k] for k in fields]).encode()).hexdigest()


def daily_file(home):
    return home / "codex-chat-organizer" / "daily-local.json"


def daily_config(home):
    p = daily_file(home)
    if p.is_symlink() or not p.resolve().is_relative_to(home) or not p.is_file():
        return {}
    cfg = json.loads(p.read_bytes())
    if (not isinstance(cfg, dict) or cfg.get("enabled") is not True
            or type(cfg.get("since")) is not int or not isinstance(cfg.get("key"), str)):
        return {}
    return cfg


def daily_enabled(home, job):
    try:
        cfg = daily_config(home)
        return (job.get("status") == "PAUSED" and cfg.get("key") == job_key(job)
                and type(cfg.get("pausedAt")) is int and cfg["pausedAt"] == job.get("updated_at"))
    except (KeyError, OSError, ValueError):
        return False


class DailyCheck:
    """Single existing listener, no extra scheduled task or persistent worker."""
    def __init__(self, home, registry):
        self.home, self.registry = home, registry
        self.worker = None
        self.next_check = 0
        self.last = None

    def poll(self):
        # No filesystem work between slots after a successful local check.
        now = time.time()
        slot = daily_slot(now)
        if self.last == slot or time.monotonic() < self.next_check:
            return
        if self.worker and self.worker.is_alive():
            return
        self.next_check = time.monotonic() + 20
        try:
            cfg = daily_config(self.home)
            if not cfg:
                return
            path = daily_file(self.home).with_name("daily-status.json")
            if path.is_symlink():
                return
            prev = json.loads(path.read_bytes()) if path.is_file() else {}
            if prev.get("key") != cfg["key"]:
                prev = {}
            if slot <= max(cfg["since"], prev.get("done", -1)):
                self.last = slot
                return
            import threading
            self.worker = threading.Thread(target=self.run, args=(slot, cfg, path, prev),
                                           name="local-daily", daemon=True)
            self.worker.start()
        except Exception:
            # A damaged opt-in must not disrupt real-time archive handling.
            return

    def run(self, slot, cfg, path, prev):
        import watch_archive as w
        root = Path(__file__).resolve().parent.parent
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        import install
        def authorized():
            info = install.task_state(self.home, self.registry)
            return info.get("localDaily") and daily_config(self.home) == cfg

        status = dict(key=cfg["key"], done=prev.get("done", -1), checked=int(time.time()),
                      sidebar=prev.get("sidebar", False), renamed=0, moves=0, state="checking")
        def save():
            if not path.is_symlink():
                install.replace_bytes(path, json.dumps(status).encode())

        try:
            with install.lock_install():
                if not authorized():
                    return
                # Another signed listener in a different login session may
                # already have handled this slot while we were waiting.
                latest = json.loads(path.read_bytes()) if path.is_file() else {}
                if latest.get("key") == cfg["key"] and latest != prev:
                    return
                try:
                    w.daily_work(self.registry, status, authorized)
                    if not authorized():
                        return
                    status["done"] = slot
                    save()
                    self.last = slot
                except Exception as exc:
                    # Only a class name, never titles, paths, prompts, IDs or RPC errors.
                    status["state"] = "deferred_" + type(exc).__name__
                    save()
                    self.next_check = time.monotonic() + 1800
        except Exception:
            self.next_check = time.monotonic() + 120
