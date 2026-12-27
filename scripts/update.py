"""Signed, unattended Windows releases for the local Codex organizer."""
import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import types
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent.parent
def _installer():
    """Use only the adjacent installer. Never import a module from PATH or the working directory."""
    source = ROOT / "install.py"
    if source.is_symlink() or source.resolve() != source:
        raise RuntimeError("unexpected installer location")
    module = types.ModuleType("install")
    module.__file__ = str(source)
    exec(compile(source.read_bytes(), str(source), "exec"), module.__dict__)
    return module


install = _installer()

REPOSITORY = 1513616138
KEY = "UlNBMQAMAAADAAAAgAEAAAAAAAAAAAAAAQAB3ju2tj6zf0HvXpSN0jQMXs97+ve6p3/2c17VyQRaY3qxOCr5k9uRRrp2IJICSKIi2nPB/jwfZKeATm9EInuyAbrX7DtfHNn3hyLneTiln0HWEd6TrZJR3uS80WUQO3MuFYtC8QHXTVERdiY4aAH+Ql75Cj+7/E+jc89bB9kdL2HG8NHtWRoMDWVu/nlz8my/at/nnQwm03B2z+ySPV6cceN2c+6X/xwZhxS4Y5i+fB1CBFEbbXuuTGcLJ6iGlZ2fwxC5v9a0xrAPcRe/ERhQFrQd14VB3ZrOy97btK6jHhy3sdOVZDUiyc8zprW52rkH9uTGGz49zmh1IGvofsGt0PUJzA6gb7CLtnTjQTtOeY29a/8AsYD83QkMRUiZc/Bvzb5uh9VjhlPj8uTyJyvvlrNqH0A64Xf5ShIAUVEt7oTfkszE5EdCDyw7AfaOWFd+btK62G4CfInQEwWDvvcmf+LGToBxwzlJwceCEA1r2/Tp3X6K2Skq9DdQntkjn6JF"
MANIFEST = "release.json"
CATEGORIES = "references/categories.md"
LIMIT = 2 * 1024 * 1024


class Hold(Exception):
    pass


def require(ok, state="unverified"):
    if not ok:
        raise Hold(state)


def canonical(body):
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def powershell(code, **fields):
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", code],
                            env={**os.environ, **fields}, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
    require(result.returncode == 0, "signature_error")
    return result.stdout.strip()


def version(body):
    v, revision = body["version"], body["revision"]
    require(re.fullmatch(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", v)
            and type(revision) is int and 0 < revision < 100000)
    return (*map(int, v.split(".")), revision)


def verify(raw):
    require(len(raw) < 32768)
    doc = json.loads(raw)
    require(set(doc) == {"release", "signature"})
    body = doc["release"]
    require(set(body) == {"version", "revision", "repository", "channel", "files"})
    require(body["repository"] == REPOSITORY and body["channel"] == "stable")
    version(body)
    require(set(body["files"]) == set(install.FILES) - {MANIFEST}, "layout_change")
    require(all(re.fullmatch("[0-9a-f]{64}", h) for h in body["files"].values()))
    require(len(base64.b64decode(doc["signature"], validate=True)) == 384)
    powershell(r"""
$ErrorActionPreference='Stop'
$pub=[Security.Cryptography.CngKey]::Import([Convert]::FromBase64String($env:CCO_PUBLIC),[Security.Cryptography.CngKeyBlobFormat]::GenericPublicBlob)
$rsa=[Security.Cryptography.RSACng]::new($pub)
try {
    if (-not $rsa.VerifyData([Convert]::FromBase64String($env:CCO_BODY),
        [Convert]::FromBase64String($env:CCO_SIGNATURE),[Security.Cryptography.HashAlgorithmName]::SHA256,
        [Security.Cryptography.RSASignaturePadding]::Pss)) {exit 1}
} finally {$rsa.Dispose();$pub.Dispose()}
""", CCO_PUBLIC=KEY, CCO_BODY=base64.b64encode(canonical(body)).decode(), CCO_SIGNATURE=doc["signature"])
    return body


def local_release(directory, keep_custom=False):
    path = directory / MANIFEST
    require(not path.is_symlink() and path.resolve().is_relative_to(directory))
    body = verify(path.read_bytes())
    for rel, expected in body["files"].items():
        f = directory / rel
        require(not f.is_symlink() and f.resolve().is_relative_to(directory))
        if not (keep_custom and rel == CATEGORIES):
            require(digest(f.read_bytes()) == expected, "local_changes")
    return body


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class GitHub:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect())
        repo = json.loads(self.get(f"/repositories/{REPOSITORY}"))
        require(repo["id"] == REPOSITORY and repo["private"] is False
                and repo.get("visibility") == "public" and repo["archived"] is False
                and repo["default_branch"] == "main"
                and re.fullmatch(r"[A-Za-z0-9-]+/codex-chat-organizer-public", repo["full_name"]),
                "unexpected_repository")
        self.base = "/repos/" + repo["full_name"]
        self.commit = json.loads(self.get(self.base + "/git/ref/heads/main"))["object"]["sha"]
        require(re.fullmatch("[0-9a-f]{40}", self.commit))

    def get(self, path, archive=False):
        # Public channel: no Git, CLI, account tokens, cookies or local metadata.
        require(path.startswith("/") and not path.startswith("//"))
        req = urllib.request.Request("https://api.github.com" + path, headers={
            "Accept": "application/vnd.github+json", "User-Agent": "Codex-Organizer-Updater"})
        try:
            stream = self.opener.open(req, timeout=15)
        except urllib.error.HTTPError as err:
            if err.code in (403, 429):
                raise Hold("rate_limited" if err.code == 429 or
                           err.headers.get("X-RateLimit-Remaining") == "0" else "access_unavailable") from None
            if err.code in (401, 404):
                raise Hold("access_unavailable") from None
            require(archive and err.code in (301, 302, 303, 307, 308))
            url = err.headers.get("Location", "")
            loc = urllib.parse.urlsplit(url)
            require(loc.scheme == "https" and loc.netloc == "codeload.github.com"
                    and loc.path.startswith("/" + self.base[7:] + "/")
                    and loc.path.endswith("/" + self.commit) and not loc.fragment,
                    "unexpected_redirect")
            stream = self.opener.open(urllib.request.Request(url), timeout=25)
        with stream:
            raw = stream.read(LIMIT + 1)
        require(len(raw) <= LIMIT)
        return raw

    def release(self):
        doc = json.loads(self.get(self.base + "/contents/" + MANIFEST + "?ref=" + self.commit))
        require(doc["type"] == "file" and doc["encoding"] == "base64")
        return base64.b64decode("".join(doc["content"].split()), validate=True)

    def bundle(self, raw, body):
        data = self.get(self.base + "/zipball/" + self.commit, archive=True)
        files = {}
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            require(sum(i.file_size for i in z.infolist()) <= LIMIT and len(z.infolist()) < 100)
            roots = set()
            for item in z.infolist():
                if item.is_dir():
                    continue
                root, _, rel = item.filename.partition("/")
                require(root not in ("", ".", "..") and "\\" not in root)
                require(not item.flag_bits & 1 and (item.external_attr >> 16) & 0o170000 in (0, 0o100000))
                roots.add(root)
                require(rel in install.FILES and rel not in files and item.file_size <= 512000)
                files[rel] = z.read(item)
            require(len(roots) == 1 and set(files) == set(install.FILES) and files[MANIFEST] == raw)
        for rel, expected in body["files"].items():
            require(digest(files[rel]) == expected)
            if rel.endswith(".py"):
                compile(files[rel], rel, "exec")
        require(f'version: "{body["version"]}"'.encode() in files["SKILL.md"])
        return files


def apply(home, current, release, files):
    """Only replace the signed skill payload. Keep all machine state outside the transaction."""
    with install.lock_install():
        skill = home / "skills" / install.NAME
        require(skill == ROOT and local_release(skill, True) == current, "changed_during_check")
        install.load_helpers(current)
        _, registry, existing, transfer, _, report = install.prepare(home)
        require(transfer is None and existing is not None and report["task"]["action"] != "blocked",
                "needs_review")
        previous = install.configure_listener(home, skill, registry, True, probe=True)
        require(previous["startup"] and previous["running"] and previous["current"], "needs_review")
        changes = {}
        for rel, new in files.items():
            path = skill / rel
            old = path.read_bytes()
            if rel == CATEGORIES and digest(old) != current["files"][rel]:
                continue
            if old != new:
                changes[path] = old, new
        require(not (home / install.NAME / "disable-auto-update").exists(), "disabled")
        install.install_files(home, (skill, registry, existing, None, changes, report))
        try:
            require(local_release(skill, True) == release)
            install.configure_listener(home, skill, registry, False, previous=previous,
                                       runtime_version=release["version"])
            install.configure_listener(home, skill, registry, True, runtime_version=release["version"])
        except Exception:
            # Never overwrite edits made during the transaction.
            if not all(path.read_bytes() == new for path, (_, new) in changes.items()):
                raise Hold("needs_review") from None
            for path, (old, _) in reversed(list(changes.items())):
                install.replace_bytes(path, old)
            require(local_release(skill, True) == current, "needs_review")
            active = install.configure_listener(home, skill, registry, True, probe=True,
                                                runtime_version=release["version"])
            install.configure_listener(home, skill, registry, False, previous=active,
                                       rollback_from=release["version"])
            raise Hold("rolled_back") from None


def cached_current(last, now, local_digest):
    # Only signature-verified successful checks are eligible. A manual command always bypasses this.
    return (isinstance(last, dict) and last.get("state") in ("current", "updated", "local_newer")
            and last.get("version") == install.VERSION and last.get("manifest") == local_digest
            and type(last.get("time")) is int and 0 <= now - last["time"] < 86400)


def check_updates(home, token, check_only=False):
    folder = home / install.NAME
    status = folder / "update-status.json"
    require(ROOT == home / "skills" / install.NAME and folder.resolve().is_relative_to(home))
    require(not status.is_symlink())
    if (folder / "disable-auto-update").exists():
        return "disabled"
    try:
        last = json.loads(status.read_bytes())
    except (OSError, ValueError):
        last = {}
    now = int(time.time())
    if not isinstance(last, dict) or type(last.get("time")) is not int:
        last = {}
    fingerprint = digest((ROOT / MANIFEST).read_bytes())
    if token and cached_current(last, now, fingerprint):
        return "already_checked"
    if token and last.get("session") == token and 0 <= now - last.get("time", 0) < 60:
        return "already_checked"

    def record(state):
        if not check_only:
            info = dict(state=state, time=int(time.time()), session=token, version=installed)
            if state in ("current", "updated", "local_newer"):
                info.update(commit=github.commit, manifest=digest((ROOT / MANIFEST).read_bytes()))
            install.replace_bytes(status, json.dumps(info).encode())
        return state

    installed = install.VERSION
    record("checking")
    try:
        current = local_release(ROOT, True)
        require(current["version"] == installed and current["revision"] == install.REVISION)
        github = GitHub()
        # Pin the public repository and branch. Reuse only a previously
        # verified manifest for this exact commit. Explicit checks still fetch it.
        if (token and last.get("state") in ("current", "updated", "local_newer") and
                last.get("commit") == github.commit and last.get("manifest") == fingerprint):
            return record("local_newer" if last["state"] == "local_newer" else "current")
        raw = github.release()
        release = verify(raw)
        if current == release:
            return record("current")
        if version(current) > version(release):
            return record("local_newer")
        require(version(release) > version(current), "older_or_reused_version")
        files = github.bundle(raw, release)
        if check_only:
            return "available"
        apply(home, current, release, files)
        installed = release["version"]
        return record("updated")
    except Hold as err:
        return record(str(err))
    except (OSError, subprocess.TimeoutExpired):
        return record("unavailable")
    except Exception:
        return record("needs_review")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--on-open")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--update", action="store_true")
    args = parser.parse_args()
    if args.on_open and not re.fullmatch(r"[0-9a-f]{24}", args.on_open):
        sys.exit(2)
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    try:
        with install.lock_install(r"Local\CodexOrganizerUpdate"):
            outcome = check_updates(home, args.on_open, args.check)
    except Exception:
        outcome = "busy_or_unavailable"
    if not args.on_open:
        print(outcome)
    sys.exit(0 if outcome in ("current", "updated", "local_newer", "available", "disabled", "already_checked") else 1)
