"""Install the Windows user-scoped parts of Codex Chat Organizer.

The desktop agent owns native task registration. This program only inspects
automation metadata, never writes a scheduler file or a chat database.
"""
import argparse
from contextlib import contextmanager
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
from types import ModuleType
from urllib.parse import quote, urlencode

ROOT = Path(__file__).resolve().parent
VERSION = "4.5.1"
REVISION = 1
NAME = "codex-chat-organizer"
TASK = "每日整理本机 Codex 新对话"
TASK_REGISTRY = "使用本机全局 AGENTS.md 整理规则中唯一的 --managed 登记表路径"
BEGIN = "<!-- codex-chat-organizer:begin -->"
END = "<!-- codex-chat-organizer:end -->"
SIDEBAR = "预检另有 needsSidebar=true 时，在本轮按技能 sidebar 模式补齐已分类项的入组及排序，不改名，不另开回合。"
FILES = ("SKILL.md", "README.md", "agents/openai.yaml", "references/categories.md",
         "references/sidebar.md", "scripts/plan.py", "scripts/sections.py",
         "scripts/watch_archive.py", "scripts/remove_empty_section.ps1",
         "scripts/migration.py", "scripts/desktop.py", "scripts/update.py", "scripts/sign_release.py",
         "INSTALL.md", "Install.cmd", "install.py", "release.json")


class SetupError(ValueError):
    """Only fixed installer messages are safe to display."""


def require(ok, reason):
    if not ok:
        raise SetupError(reason)


def load_source(name, expected=None):
    # Read the exact .py file, never an adjacent package, extension or cached bytecode.
    path = ROOT / "scripts" / (name + ".py")
    require(not path.is_symlink() and path.resolve() == path, "安装包脚本被重定向")
    source = path.read_bytes()
    if expected is not None:
        require(hashlib.sha256(source).hexdigest() == expected, "验签后源文件变化，未安装")
    module = ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    saved_path = sys.path[:]
    try:
        exec(compile(source, str(path), "exec"), module.__dict__)
    finally:
        sys.path[:] = saved_path
    return module


def load_helpers(release):
    """Both installers call this only after local_release verified the bundle."""
    for name in ("plan", "sections", "migration", "desktop", "watch_archive"):
        load_source(name, release["files"]["scripts/" + name + ".py"])


def check_destination(home, updater, release):
    """Accept only a complete installation signed for this public channel."""
    skill = home / "skills" / NAME
    require(not skill.is_symlink() and skill.resolve() == skill, "原技能目录被重定向，未覆盖")
    if skill.exists() and any(skill.iterdir()):
        try:
            current = release if skill == ROOT else updater.local_release(skill, True)
        except (updater.Hold, OSError, ValueError, TypeError, KeyError):
            raise SetupError("已有技能来源不同、内容变化或签名不明，未覆盖原安装") from None
        require(current == release or updater.version(current) < updater.version(release),
                "已有版本更新或同版内容不同，未覆盖原安装")
        return current["version"]
    state = home / NAME
    require(not state.is_symlink() and state.resolve() == state, "原配置目录被重定向")
    require(not state.exists() or all(p.name == "disable-auto-update" for p in state.iterdir()),
            "检测到既有整理配置，未迁移或覆盖")
    return None


def rules(skill, registry, python):
    return f"""{BEGIN}
## 本机 Codex 对话自动整理
只在本机桌面主对话执行，尊重不整理、只读及禁用工具。排除子代理、自动化、工具续跑及远端。首次明确请求含简短问答和宿主 create_thread 首次 codex_delegation/input，粘贴内容无效。先读 "{skill.as_posix()}/SKILL.md" 走精简首轮，只整理当前项，不另报。旧对话不重复。
原生 list_threads 逐页 history、codex、local、archived=false、limit=50 取未归档全量，按 CODEX_THREAD_ID 核实。保留【前缀】原题、项目及 null、置顶和手动组。按技能执行全局入组、最新优先及空组双检，禁止写库、删除或归档对话。
技能目录用 "{python.as_posix()}" -B -X utf8 scripts/sections.py --all-local --managed "{registry.as_posix()}"。续聊先加 --probe-empty，仅 needsCheck=true 再按技能 --cleanup-only，连续两次完整重算均在 cleanup 才清理已登记空组。无事静默。
{SIDEBAR}
{END}"""


def plan_rules(home, original, skill, *, installed=True):
    import migration
    text = original.decode("utf-8-sig")
    bom = b"\xef\xbb\xbf" if original.startswith(b"\xef\xbb\xbf") else b""
    eol = "\r\n" if "\r\n" in text else "\n"
    kind, _, block, _ = migration.rule_parts(text, BEGIN, END)
    require(kind == "new" or (installed and kind == "managed"),
            "已有整理规则不属于本公开版，未修改")
    if kind == "managed":
        require(migration.registry_path(block) == home / NAME / "global" / migration.LOG
                and all(k in block for k in ("--probe-empty", "--cleanup-only", "codex_delegation/input")),
                "原有规则或登记表位置不匹配，保留原设置")
    registry, existing, transfer, counts = migration.plan_registry(home, skill, ROOT, block)
    require(transfer is None and registry == home / NAME / "global" / migration.LOG,
            "检测到非公开版登记表，未迁移")
    updated = text
    if kind == "new":
        addition = rules(skill, registry, Path(sys.executable)).replace("\n", eol)
        updated = text + (eol * 2 if text else "") + addition + eol
    data = bom + updated.encode("utf-8")
    require(len(data) <= 32768 or data == original, "全局规则超出默认读取容量，未截断旧内容")
    return data, kind, registry, existing, transfer, counts


def replace_bytes(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(content)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def prepare(home, previous=None):
    skill = home / "skills" / NAME
    agents = home / "AGENTS.md"
    for path in (skill, agents, home / NAME, home / NAME / "global"):
        require(not path.is_symlink() and path.resolve() == path, "安装目录被重定向")
    if ROOT == skill:
        previous = VERSION  # The signed updater runs from the verified installed copy.
    original = agents.read_bytes() if agents.exists() else None
    data, kind, registry, existing, transfer, counts = plan_rules(
        home, original or b"", skill, installed=bool(previous))
    desired = {skill / rel: (ROOT / rel).read_bytes() for rel in FILES}
    require(f'version: "{VERSION}"'.encode() in desired[skill / "SKILL.md"], "技能版本不匹配")
    desired[agents] = data
    changes = {}
    custom = False
    for dest, payload in desired.items():
        require(not dest.is_symlink() and dest.resolve().is_relative_to(home),
                "安装路径指向配置目录之外，已停止")
        old = dest.read_bytes() if dest.exists() else None
        if dest == agents:
            require(old == original, "安装期间规则已变化")
        if old != payload:
            if dest == skill / "references/categories.md" and old is not None:
                # All previous distributions use the same category reference.
                require(old.strip(), "原分类文件为空，未覆盖")
                custom = old.replace(b"\r\n", b"\n") != payload.replace(b"\r\n", b"\n")
                continue
            changes[dest] = old, payload
    task = task_state(home, registry)
    require(previous or (existing is None and transfer is None and task["action"] in ("create", "blocked")),
            "发现既有整理任务或登记表，请核对原安装，未接管")
    mode = "upgrade" if previous else "install"
    if previous == VERSION and not changes and existing is not None:
        mode = "reinstall"
    report = dict(mode=mode, previousVersion=previous, scope=kind, customCategories=custom,
                  receipts=counts, task=task)
    return skill, registry, existing, transfer, changes, report


def install_files(home, plan, check_only=False):
    skill, registry, existing, transfer, changes, report = plan
    if check_only:
        require(not changes and existing is not None, "文件、规则或登记表尚未配置完成")
        return 0
    require(report["task"]["action"] != "blocked", report["task"].get("reason"))
    backup = home / NAME / "backups" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    require(backup.resolve().is_relative_to(home), "备份位置不在本机配置目录")
    if transfer:
        source, raw, payload = transfer
        require(source.read_bytes() == raw, "原登记表已变化")
    else:
        payload = b""
    if existing is None:
        require(registry.resolve().is_relative_to(home), "不能在外部重建登记表")
        changes = {registry: (None, payload), **changes}
    else:
        require(registry.read_bytes() == existing, "原登记表已变化")
    written = []
    try:
        for dest, (old, new) in changes.items():
            require((dest.read_bytes() if dest.exists() else None) == old, "安装期间源文件变化")
            if old is not None:
                replace_bytes(backup / dest.relative_to(home), old)
                require((backup / dest.relative_to(home)).read_bytes() == old, "备份核验失败")
                replace_bytes(dest, new)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as f:
                    f.write(new)
            written.append(dest)
            require(dest.read_bytes() == new, "文件写入核验失败")
        if transfer:
            require(source.read_bytes() == raw, "迁移期间原登记表已变化")
    except Exception:
        for dest in reversed(written):
            old, new = changes[dest]
            if dest.read_bytes() == new:
                if old is None:
                    dest.unlink()
                else:
                    replace_bytes(dest, old)
        raise
    return len(changes)


def local_time():
    # A fixed local daily schedule cannot represent two alternating UTC offsets.
    now = datetime.now()
    offsets = {datetime(now.year + n, m, 15, 12).astimezone().utcoffset()
               for n in (0, 1) for m in range(1, 13)}
    if len(offsets) != 1:
        return None
    local = datetime(2025, 1, 1, 13, tzinfo=timezone.utc) + offsets.pop()
    return local.strftime("%H:%M")


def daily_match(rule, clock):
    if not clock or not isinstance(rule, str):
        return False
    params = dict(part.split("=", 1) for part in rule.removeprefix("RRULE:").split(";") if "=" in part)
    hour, minute = map(int, clock.split(":"))
    return (set(params) <= {"FREQ", "BYHOUR", "BYMINUTE", "BYSECOND", "INTERVAL"}
            and params.get("FREQ") == "DAILY" and params.get("INTERVAL", "1") == "1"
            and params.get("BYHOUR", "").isdigit() and int(params["BYHOUR"]) == hour
            and params.get("BYMINUTE", "").isdigit() and int(params["BYMINUTE"]) == minute
            and params.get("BYSECOND", "0") == "0")


def task_candidate(job):
    name, prompt = job.get("name"), job.get("prompt")
    require(isinstance(name, str) and isinstance(prompt, str), "任务元数据不完整")
    tools = "list_threads" in prompt and "set_thread_title" in prompt
    organizer = NAME in prompt or "scripts/sections.py" in prompt
    purpose = "本机" in prompt and "分类" in prompt and ("未归档" in prompt or "补漏" in prompt)
    related = (name.strip() == TASK or organizer or (tools and purpose)
               or ("codex" in name.casefold() and "对话" in name
                   and any(s in name for s in ("补漏", "整理", "分类"))))
    if not related:
        return False
    require(purpose and (organizer or tools) and (tools or "补漏" in prompt),
            "发现疑似整理任务，无法确认用途，未覆盖或新建")
    return True


def task_state(home, registry):
    clock = local_time()
    report = {"name": TASK, "localTime": clock, "beijingTime": "21:00"}
    folder = home / "automations"
    matched = []
    try:
        require(not folder.is_symlink() and folder.resolve().is_relative_to(home), "任务目录被重定向")
        for entry in folder.iterdir() if folder.exists() else ():
            if not entry.is_dir():
                continue
            config = entry / "automation.toml"
            require(not entry.is_symlink() and not config.is_symlink()
                    and config.resolve().is_relative_to(folder) and config.is_file(), "任务目录不完整")
            job = tomllib.loads(config.read_text(encoding="utf-8-sig"))
            if task_candidate(job):
                require(job.get("id") == entry.name, "无法确认任务标识")
                matched.append(job)
    except (ValueError, OSError):
        return dict(report, action="blocked", reason="任务列表不完整或存在无法确认的整理任务")
    if len(matched) > 1:
        return dict(report, action="blocked", reason="存在多个同名或同用途任务，保留原状")
    if not clock:
        return dict(report, action="blocked", reason="本地时区有夏令时，需确认原生固定北京时间支持")
    if not matched:
        if (home / NAME / "task-create.pending").exists():
            return dict(report, action="blocked", reason="上次任务创建尚未核实，只能回读，不能再次创建")
        return dict(report, action="create")
    job = matched[0]
    if job.get("kind") != "heartbeat" or not job.get("target_thread_id"):
        return dict(report, action="blocked", reason="已有整理任务类型或目标不明确")
    prompt = job["prompt"]
    report["name"] = job["name"]
    from desktop import daily_enabled
    local = daily_enabled(home, job)
    compatible = (daily_match(job.get("rrule"), clock)
          and job.get("notification_policy") == "failed_runs_only"
          and NAME in prompt and "--all-local" in prompt
          and (TASK_REGISTRY in prompt or registry.as_posix() in prompt.replace("\\", "/"))
          and "cleanup" in prompt)
    state = job.get("status")
    if state not in ("ACTIVE", "PAUSED"):
        return dict(report, action="blocked", reason="任务状态不明，保留原状")
    ok = compatible and (state == "ACTIVE" or local)
    action = "keep" if ok else "paused" if state == "PAUSED" else "update"
    return dict(report, action=action, id=job["id"], localDaily=local and ok,
                compatible=compatible, nativeStatus=state,
                target=job["target_thread_id"])


def reserve_creation(home, registry):
    # The native call occurs after this process exits. Keep the claim even if
    # the client times out. A missing response is not proof of a failed write.
    task = task_state(home, registry)
    if task["action"] == "create":
        with (home / NAME / "task-create.pending").open("xb") as f:
            f.write(b"awaiting-native-readback\n")
        task["reserved"] = True
    return task


def task_text():
    return (
        f"北京时间每天 21:00 按本机 ${NAME} 的 daily 精简模式补漏，逾期合并一次，不改计划。"
        "仅处理本机未归档 Codex。原生 list_threads 每页 history、codex、local、archived=false、limit=50，"
        "工具内读完全部分页，不向模型展开全表。已有【分类】保留原题，漏项含手动标题用 set_thread_title，"
        "仅歧义时看少量目标摘要。每步前后回读。"
        f"本机技能目录 scripts/sections.py --brief --all-local，{TASK_REGISTRY}，不明确时停止。"
        "补入组、最新优先，连续两次完整核实 cleanup 才清已登记空组。禁止改项目、手动组、置顶、数据库、"
        "删除或归档对话、读其他设备或云端、另建任务或对话。技能缺失时仅按已知规则补命名。只报告脱敏改名与异常。"
    )


def task_report(task, *, native=False):
    # Native tooling needs identifiers only to recheck a specific binding.
    fields = {"action", "reason", "localTime", "beijingTime", "localDaily", "compatible",
              "nativeStatus", "reserved"}
    if native:
        fields.update(("id", "target"))
    return {k: v for k, v in task.items() if k in fields}


def listener_python():
    executable = Path(sys.executable)
    require(executable.is_absolute() and not executable.drive.startswith("\\\\"),
            "必须使用本机可信 Python 解释器")
    pythonw = executable.resolve(strict=True).with_name("pythonw.exe")
    require(not pythonw.drive.startswith("\\\\") and pythonw.is_file()
            and not pythonw.is_symlink() and pythonw.resolve(strict=True) == pythonw,
            "缺少可信的配套 pythonw.exe 或路径被重定向")
    return pythonw


def configure_listener(home, skill, registry, check_only, *, probe=False, previous=None,
                       runtime_version=None, rollback_from=None):
    runtime_version = runtime_version or VERSION
    from watch_archive import listener_build
    previous = previous or {}
    build = listener_build(ROOT / "scripts")
    if not probe:
        require(listener_build(skill / "scripts") == build, "监听代码核验失败，未重启")
    pythonw = listener_python()
    script = skill / "scripts/watch_archive.py"
    args = f'-I -B -X utf8 "{script}" --managed "{registry.as_posix()}"'
    if home != Path.home() / ".codex":
        args += f' --codex-home "{home}"'
    status = registry.with_name("archive-watch-status.json")
    require(not status.is_symlink() and status.resolve() == status, "监听状态路径被重定向")
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP", "HOMEDRIVE", "HOMEPATH",
        "USERNAME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
        "PROGRAMFILES(X86)", "COMSPEC", "SYSTEMDRIVE"}}
    env.update(CCO_EXE=str(pythonw), CCO_ARGS=args, CCO_DIR=str(script.parent),
               CCO_STATUS=str(status), CCO_READONLY=str(int(check_only or probe)), CODEX_HOME=str(home),
               CCO_PROBE=str(int(probe)), CCO_WAIT_FOR_ARCHIVE="1", CCO_BUILD=build,
               CCO_VERSION=runtime_version, CCO_MAX_VERSION=rollback_from or runtime_version,
               CCO_OLD_ID=previous.get("processId", ""), CCO_OLD_TICKS=previous.get("startTicks", ""))
    # All local paths are data. Do not insert them in PowerShell program text.
    code = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$startup=[Environment]::GetFolderPath('Startup')
if (-not $startup) {throw 'Startup unavailable'}
$path=Join-Path $startup 'Codex 空分组自动清理.lnk'
$exe=$env:CCO_EXE
function Test-OrganizerShortcut($shortcut) {
    return [string]::Equals($shortcut.TargetPath, $exe, [StringComparison]::OrdinalIgnoreCase) -and
        [string]::Equals($shortcut.WorkingDirectory, $env:CCO_DIR, [StringComparison]::OrdinalIgnoreCase) -and
        [string]::Equals($shortcut.Arguments, $env:CCO_ARGS, [StringComparison]::Ordinal)
}
$exists=Test-Path -LiteralPath $path
if ($exists -and ((Get-Item -LiteralPath $path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {exit 41}
$shell=New-Object -ComObject WScript.Shell
$link=$shell.CreateShortcut($path)
$matching=$exists -and (Test-OrganizerShortcut $link)
if ($exists -and -not $matching) {exit 41}
if (-not $matching -and $env:CCO_READONLY -eq '0') {
    $link.TargetPath=$env:CCO_EXE
    $link.Arguments=$env:CCO_ARGS
    $link.WorkingDirectory=$env:CCO_DIR
    $link.Description='Codex 归档时清理已核实的本机空自动组'
    $link.WindowStyle=7
    $link.Save()
    $link=$shell.CreateShortcut($path)
    $matching=Test-OrganizerShortcut $link
}
if (-not $matching -and $env:CCO_PROBE -ne '1') {throw 'Startup not verified'}
$sessionId=(Get-Process -Id $PID).SessionId
$selfSid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
function Get-OrganizerInstance {
    $instances=@(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe' OR Name='python3.exe' OR Name='py.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -match 'codex-chat-organizer[\\/]scripts[\\/]watch_archive\.py(?:["\s]|$)' })
    if ($instances.Count -gt 1) {throw 'Multiple archive listeners'}
    if (-not $instances.Count) {return}
    $item=$instances[0]
    $allowed=@(('"'+$exe+'" '+$env:CCO_ARGS), ($exe+' '+$env:CCO_ARGS))
    if ($item.SessionId -ne $sessionId -or
        -not [string]::Equals($item.ExecutablePath, $exe, [StringComparison]::OrdinalIgnoreCase) -or
        $item.CommandLine.TrimEnd() -cnotin $allowed -or
        (Invoke-CimMethod -InputObject $item -MethodName GetOwnerSid).Sid -ne $selfSid) {
        throw 'Other listener or owner; preserved'
    }
    return $item
}
function Get-OrganizerRecord($item) {
    $born=([DateTimeOffset]$item.CreationDate).ToUnixTimeSeconds()
    for ($i=0; $i -lt 24; $i++) {
        try {$record=Get-Content -LiteralPath $env:CCO_STATUS -Raw -Encoding UTF8 | ConvertFrom-Json} catch {$record=$null}
        if ($record -and $record.pid -eq $item.ProcessId -and $record.time -ge $born -and
            $record.version -and $record.state -and $record.state -notlike 'startup_failed*') {return $record}
        Start-Sleep -Milliseconds 150
    }
    throw 'No live listener status'
}
function Stop-PreviousOrganizer($item,$record) {
    if (-not $matching -or $env:CCO_READONLY -ne '0' -or
        $env:CCO_OLD_ID -ne [string]$item.ProcessId -or $env:CCO_OLD_TICKS -ne [string]$item.CreationDate.Ticks) {
        throw 'Listener changed since preflight'
    }
    $proc=Get-Process -Id $item.ProcessId
    $null=$proc.Handle
    if ($proc.Path -ne $exe -or [Math]::Abs(($proc.StartTime-$item.CreationDate).TotalSeconds) -gt 1) {
        throw 'PID changed; preserved'
    }
    if ($record.stopProtocol -eq 1) {
        $event=[Threading.EventWaitHandle]::OpenExisting('Local\CodexOrganizerStop_'+$item.ProcessId)
        try {if (-not $event.Set()) {throw 'Stop request failed'}} finally {$event.Dispose()}
    } else {throw 'Unknown listener protocol; preserved'}
    if (-not $proc.WaitForExit(70000)) {throw 'Listener has not exited'}
    if (Get-OrganizerInstance) {throw 'Another listener appeared'}
}
$item=Get-OrganizerInstance
$action='keep'
if ($item) {
    $record=Get-OrganizerRecord $item
    if ([version]$record.version -gt [version]$env:CCO_MAX_VERSION) {throw 'Newer listener; preserved'}
    $outdated=$record.build -ne $env:CCO_BUILD -or $record.version -ne $env:CCO_VERSION
    if ($outdated -and $record.stopProtocol -ne 1) {throw 'Unknown listener protocol'}
    if ($outdated -and $env:CCO_READONLY -eq '0') {
        Stop-PreviousOrganizer $item $record
        $action='restart'
        $item=$null
    }
}
if (-not $item -and $env:CCO_PROBE -eq '1') {
    [pscustomobject]@{startup=$matching;running=$false} | ConvertTo-Json -Compress
    exit 0
}
if (-not $item -and $env:CCO_READONLY -eq '0') {
    if ($action -ne 'restart') {$action='start'}
    $started=Start-Process -FilePath $exe -ArgumentList $env:CCO_ARGS -WorkingDirectory $env:CCO_DIR -WindowStyle Hidden -PassThru
    Start-Sleep -Milliseconds 250
    $item=Get-OrganizerInstance
    if (-not $item -or $item.ProcessId -ne $started.Id -or $started.HasExited) {throw 'Start not verified'}
    $record=Get-OrganizerRecord $item
}
if (-not $item) {throw 'No archive listener'}
$again=Get-OrganizerInstance
if (-not $again -or $again.ProcessId -ne $item.ProcessId -or $again.CreationDate -ne $item.CreationDate) {
    throw 'Listener changed during verification'
}
[pscustomobject]@{startup=$matching;running=$true;version=$record.version;state=$record.state;
    current=($record.build -eq $env:CCO_BUILD -and $record.version -eq $env:CCO_VERSION);
    action=$action;instances=1;processId=[string]$item.ProcessId;startTicks=[string]$item.CreationDate.Ticks} | ConvertTo-Json -Compress
"""
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", code],
                            cwd=home, env=env, capture_output=True, timeout=105,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    require(result.returncode != 41, "登录启动项的路径、工作目录或参数不匹配，已保留，未执行")
    require(result.returncode == 0, "监听器身份或启停结果无法核实，未重复启动。请用 --check 核对状态")
    info = json.loads(result.stdout.decode("utf-8-sig"))
    if not probe:
        require(info["current"] and info["running"] and info["startup"] and info["instances"] == 1,
                "监听器尚未加载当前版本，请运行一键安装修复")
        for key in ("processId", "startTicks", "state"):
            info.pop(key, None)
    return info


def preflight(home):
    require(sys.platform == "win32", "一键安装仅支持 Windows")
    require(home.is_absolute() and not home.drive.startswith("\\\\") and not home.resolve().drive.startswith("\\\\")
            and home.is_dir() and (home / "state_5.sqlite").is_file()
            and (home / ".codex-global-state.sqlite").is_file(), "请先打开本机 Codex 桌面端并完成初始化")
    require(all(not any(c in str(p) for c in ('"', '\r', '\n', '\u0060')) for p in (home, Path(sys.executable))),
            "路径包含不支持的字符")
    listener_python()
    cli = Path(os.environ["LOCALAPPDATA"]) / "Programs/OpenAI/Codex/bin/codex.exe"
    require(cli.is_file(), "缺少本机桌面版 Codex CLI")
    for rel in FILES:
        path = ROOT / rel
        require(path.is_file() and not path.is_symlink() and path.resolve() == path, "安装包不完整或被重定向")
        if rel.endswith(".py"):
            compile(path.read_bytes(), rel, "exec")


@contextmanager
def lock_install(name=r"Local\CodexChatOrganizerSetup"):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    handle = kernel.CreateMutexW(None, False, name)
    require(handle and ctypes.get_last_error() != 183, "另一个安装程序正在运行")
    try:
        yield
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def sidebar_addition(raw, registry):
    """Only supplement a verified public installation on explicit request."""
    import migration
    text = raw.decode("utf-8-sig")
    kind, before, block, after = migration.rule_parts(text, BEGIN, END)
    require(kind == "managed" and "--probe-empty" in block
            and "--cleanup-only" in block and migration.registry_path(block) == registry,
            "旧整理规则缺少预检或登记表，请先完成安全迁移")
    if "needsSidebar=true" in block:
        return raw
    eol = "\r\n" if "\r\n" in block else "\n"
    body = block + ("" if block.endswith("\n") else eol) + SIDEBAR + eol
    # rule_parts removes the markers from all three components.
    updated = before + BEGIN + body + END + after
    k, left, new_block, right = migration.rule_parts(updated, BEGIN, END)
    require((k, left, right) == (kind, before, after) and new_block.startswith(block)
            and migration.registry_path(new_block) == registry, "无法保留原有整理规则")
    return (b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b"") + updated.encode()


def enable_local_daily(home, plan):
    """Explicit opt-in. This process never creates, pauses or edits a native job."""
    import time
    import desktop
    import watch_archive
    skill, registry, existing, transfer, changes, report = plan
    task = report["task"]
    require(ROOT == skill and existing is not None and transfer is None,
            "请先完成自动升级，再从已安装的技能目录启用")
    require(task.get("compatible") and task["action"] in ("keep", "paused"),
            "须有唯一且与本机全局整理设置一致的 21:00 任务，未创建或修改任务")
    require(not (home / NAME / "task-create.pending").exists(), "任务仍在待核实状态")
    listener = configure_listener(home, skill, registry, True)
    require(listener["instances"] == 1 and listener["current"] and listener["startup"],
            "须先核实唯一的本机监听器和登录启动项")
    require(task["target"] in watch_archive.daily_index(), "未能核实任务绑定的本机主对话")
    jobfile = home / "automations" / task["id"] / "automation.toml"
    original = jobfile.read_bytes()
    job = tomllib.loads(original.decode("utf-8-sig"))
    require(task_state(home, registry) == task and job["status"] == task["nativeStatus"]
            and job["target_thread_id"] == task["target"] and type(job.get("updated_at")) is int,
            "原任务已变化，保留现状")
    expected = desktop.job_key(job)
    require(os.environ.get("CCO_EXPECTED_BINDING", expected) == expected,
            "任务与暂停前的核对结果不一致，未接管")
    path = desktop.daily_file(home)
    require(not path.is_symlink() and path.resolve().is_relative_to(home / NAME), "本机设置路径异常")
    prior = path.read_bytes() if path.exists() else None
    cfg = desktop.daily_config(home)
    require(prior is None or cfg.get("key") == expected, "本地补漏标记冲突，未替换")
    agents = home / "AGENTS.md"
    require(set(changes).issubset({agents}), "已安装文件尚未同步，请先完成升级")
    raw = agents.read_bytes()
    edits = {}
    new = sidebar_addition(raw, registry)
    if new != raw:
        checked = plan_rules(home, new, skill)
        require(checked[0] == new and checked[2] == registry, "无法安全补充原有规则")
        edits[agents] = raw, new
    paused = job["status"] == "PAUSED"
    changed = 0
    if paused:
        # Do not replay a slot already owned by the native task. Existing
        # installations keep their actual catch-up slot and review cache.
        since = cfg["since"] if task.get("localDaily") else desktop.daily_slot(time.time())
        new_cfg = dict(enabled=True, key=expected, since=since, pausedAt=job["updated_at"])
        if cfg != new_cfg:
            edits[path] = prior, json.dumps(new_cfg).encode()
        require(jobfile.read_bytes() == original and task_state(home, registry) == task,
                "原任务已变化，未接管")
        changed = install_files(home, (skill, registry, existing, None, edits, report))
        task = task_state(home, registry)
        require(jobfile.read_bytes() == original and task.get("localDaily")
                and task["action"] == "keep", "回读未确认接管，禁止新建任务")
    out = dict(version=VERSION, installerRevision=REVISION, listener=listener,
               task=task_report(task, native=not paused), needsPause=not paused, changed=changed)
    if not paused:
        out["binding"] = expected
    print(json.dumps(out))
    return 0


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    group = cli.add_mutually_exclusive_group(required=True)
    group.add_argument("--desktop", action="store_true", help="Interactive Windows setup")
    group.add_argument("--codex", action="store_true", help="Setup inside the current local Codex turn")
    group.add_argument("--check", action="store_true", help="Read back installation without writing")
    group.add_argument("--enable-local-daily", action="store_true",
                       help="Explicitly pair the local listener with the single paused organizer")
    group.add_argument("--claim-task", action="store_true", help="Recheck before a native write and reserve a single creation")
    args = cli.parse_args()
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    preflight(home)
    home = home.resolve()
    # The entry points and embedded verifier are bootstrap code. Obtain them
    # from a trusted source before running setup, even for a read-only check.
    updater = load_source("update")
    with lock_install():
        try:
            release = updater.local_release(ROOT, ROOT == home / "skills" / NAME)
        except updater.Hold:
            raise SetupError("安装包签名或文件校验失败，未安装") from None
        require(release["version"] == VERSION and release["revision"] == REVISION, "安装包版本不一致")
        previous_version = check_destination(home, updater, release)
        load_helpers(release)
        plan = prepare(home, previous_version)
        # The plan snapshots its payload after verification. Check those
        # exact bytes again before writing or launching the installed copy.
        for path, (_, data) in plan[4].items():
            if path.is_relative_to(plan[0]):
                rel = path.relative_to(plan[0]).as_posix()
                if rel == updater.MANIFEST:
                    require(updater.verify(data) == release, "安装包清单已变化")
                else:
                    require(hashlib.sha256(data).hexdigest() == release["files"][rel], "安装包已变化")
        skill, registry, _, _, _, report = plan
        task = report["task"]
        if args.enable_local_daily:
            return enable_local_daily(home, plan)
        previous = None
        if not (args.check or args.claim_task):
            require(task["action"] != "blocked", task.get("reason"))
            previous = configure_listener(home, skill, registry, True, probe=True)
            require(previous_version or not (previous["startup"] or previous["running"]),
                    "发现旧启动项或监听器，保留原状，未接管")
        changed = install_files(home, plan, args.check or args.claim_task)
        if changed:
            require(updater.local_release(skill, True) == release, "落盘文件不匹配，未启动监听器")
        listener = configure_listener(home, skill, registry, args.check or args.claim_task, previous=previous)
        if args.claim_task:
            require(task["action"] != "blocked", task.get("reason"))
            task = reserve_creation(home, registry) if task["action"] == "create" else task_state(home, registry)
            require(task["action"] != "create" or task.get("reserved"), "原任务发生变化，禁止另建")
        else:
            task = task_state(home, registry)
        if not args.check and task["action"] == "keep":
            pending = home / NAME / "task-create.pending"
            if pending.is_file() and not pending.is_symlink() and pending.read_bytes() == b"awaiting-native-readback\n":
                pending.unlink()
        report["task"] = task_report(task, native=args.codex or args.claim_task)
    if args.desktop:
        label = {"install": "全新安装", "upgrade": "就地升级", "reinstall": "重复安装核验"}[report["mode"]]
        state = {"keep": "已复用", "restart": "已重启", "start": "已启动"}[listener["action"]]
        print(f"V{VERSION} {label}完成，归档监听器{state}，已核实单实例和登录启动。")
        if task["action"] == "blocked":
            raise SetupError(task["reason"])
        if task["action"] == "paused":
            print("原任务已暂停，保持原状。若要由本机监听器接管，请按 INSTALL.md 启用本地补漏。")
            return 0
        if task.get("localDaily"):
            print("已核对本地 21:00 补漏，原任务保持暂停。")
            return 0
        if task["action"] != "keep":
            prompt = (f"请按本机已安装的 ${NAME} 技能目录下 INSTALL.md 的原生任务步骤，"
                      f"为 Codex 对话整理公开版 V{VERSION} 创建或更新唯一的「{TASK}」，"
                      "每天北京时间 21:00 使用模型补漏，启用后回读。保留已有手动分组和置顶，不创建测试对话。")
            print("每日补漏可选，原生任务会使用模型。若要启用，请向本机 Codex 发送预填请求或复制下面这句话。")
            print(prompt)
            try:
                os.startfile("codex://new?" + urlencode({"prompt": prompt}, quote_via=quote))
            except OSError:
                pass
            return 3
        print("已核对现有 21:00 任务处于启用状态，无需重复创建。")
        return 0
    out = dict(report, version=VERSION, installerRevision=REVISION, updated=changed, listener=listener,
               autoUpdate=not (home / NAME / "disable-auto-update").exists(),
               taskReady=task["action"] == "keep")
    if not args.check and task["action"] in ("create", "update"):
        out["taskPrompt"] = task_text()
    print(json.dumps(out, ensure_ascii=False))
    if task["action"] == "blocked":
        return 2
    return 3 if args.check and not out["taskReady"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("安装未全部完成。", str(exc) if isinstance(exc, SetupError) else type(exc).__name__,
              file=sys.stderr)
        sys.exit(1)
