"""Explicit release step on the Windows signing machine, never run at startup."""
import base64
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from update import KEY, ROOT, MANIFEST, REPOSITORY, canonical, digest, install, powershell, verify, version


def sign():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    if ROOT == home / "skills" / install.NAME or sys.argv[1:] != ["--sign"]:
        sys.exit("Run explicitly from the reviewed release source with --sign.")
    files = {}
    for rel in install.FILES:
        if rel == MANIFEST:
            continue
        path = ROOT / rel
        if path.is_symlink() or not path.resolve().is_relative_to(ROOT):
            sys.exit("Unexpected source path")
        data = path.read_bytes()
        if rel.endswith(".py"):
            compile(data, rel, "exec")
        files[rel] = digest(data)
    body = dict(version=install.VERSION, revision=install.REVISION, repository=REPOSITORY,
                channel="stable", files=files)
    path = ROOT / MANIFEST
    if path.exists():
        prior = verify(path.read_bytes())
        if prior == body:
            return
        if version(prior) >= version(body):
            sys.exit("Increase VERSION or REVISION before publishing a changed release.")
    sig = powershell(r"""
$ErrorActionPreference='Stop'
$key=[Security.Cryptography.CngKey]::Open('CodexChatOrganizer.Public.1513616138',
    [Security.Cryptography.CngProvider]::MicrosoftSoftwareKeyStorageProvider)
$rsa=[Security.Cryptography.RSACng]::new($key)
try {
    if ($key.KeySize -ne 3072 -or [int]$key.ExportPolicy -ne 0) {throw 'Unexpected key policy'}
    $pub=[Convert]::ToBase64String($key.Export([Security.Cryptography.CngKeyBlobFormat]::GenericPublicBlob))
    if ($pub -cne $env:CCO_PUBLIC) {throw 'Wrong signing identity'}
    $signature=$rsa.SignData([Convert]::FromBase64String($env:CCO_BODY),
        [Security.Cryptography.HashAlgorithmName]::SHA256,[Security.Cryptography.RSASignaturePadding]::Pss)
    [Console]::Write([Convert]::ToBase64String($signature))
} finally {$rsa.Dispose();$key.Dispose()}
""", CCO_PUBLIC=KEY, CCO_BODY=base64.b64encode(canonical(body)).decode())
    raw = (json.dumps(dict(release=body, signature=sig.decode("ascii")), indent=2) + "\n").encode()
    if verify(raw) != body:
        sys.exit("Signature mismatch")
    install.replace_bytes(path, raw)


if __name__ == "__main__":
    sign()
    print("Signed release verified")
