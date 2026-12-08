"""Download a pinned Zed for Windows and unpack it into <repo>/.tmp/e2e/.

Zed for Windows ships only as an Inno Setup installer. Running that installer
would register an AppX package and an uninstall entry, so instead it is
unpacked with innounp (the tool Scoop uses for Zed), which makes no system
changes. Both downloads are checked against pinned SHA-256 hashes.

    python e2e/setup_zed.py            # prints the path to Zed.exe
    python e2e/setup_zed.py --force    # re-download and re-extract
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ZED_VERSION = "1.31.0"
ZED_URL = f"https://github.com/zed-industries/zed/releases/download/v{ZED_VERSION}/Zed-x86_64.exe"
ZED_SHA256 = "03292dedf0ab8be2e83d5bac0b19a2f17efef2c6df025ec2b741d0cb166aa473"

INNOUNP_URL = "https://github.com/jrathlev/InnoUnpacker-Windows-GUI/releases/download/ui_2_2_14/innounp-2.zip"
INNOUNP_SHA256 = "078ddb005aa17e669f0b5545980bff92200f7401418174172dca0d75f9e5d8f0"

REPO = Path(__file__).resolve().parents[1]
E2E_TMP = REPO / ".tmp" / "e2e"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url: str, dest: Path, sha256: str) -> Path:
    if dest.is_file() and _sha256(dest) == sha256:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    print(f"downloading {url}", file=sys.stderr)
    with urllib.request.urlopen(url) as r, open(part, "wb") as f:
        shutil.copyfileobj(r, f)
    got = _sha256(part)
    if got != sha256:
        part.unlink()
        raise SystemExit(f"checksum mismatch for {url}: expected {sha256}, got {got}")
    part.replace(dest)
    return dest


def innounp() -> Path:
    tool_dir = E2E_TMP / "innounp"
    exe = tool_dir / "innounp.exe"
    if not exe.is_file():
        z = download(INNOUNP_URL, E2E_TMP / "downloads" / "innounp-2.zip", INNOUNP_SHA256)
        with zipfile.ZipFile(z) as zf:
            zf.extract("innounp.exe", tool_dir)
    return exe


def zed_dir() -> Path:
    return E2E_TMP / f"zed-{ZED_VERSION}"


def ensure_zed(force: bool = False) -> Path:
    """Return the path to Zed.exe, downloading and unpacking it if needed."""
    out = zed_dir()
    exe = out / "Zed.exe"
    if exe.is_file() and not force:
        return exe
    if sys.platform != "win32":
        raise SystemExit("the e2e setup only supports Windows")
    installer = download(ZED_URL, E2E_TMP / "downloads" / f"Zed-{ZED_VERSION}-x86_64.exe", ZED_SHA256)
    staging = E2E_TMP / f"zed-{ZED_VERSION}.unpack"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    # -x: extract with paths, -b: batch (no prompts), -d: output dir
    subprocess.run([str(innounp()), "-x", "-b", f"-d{staging}", str(installer)],
                   check=True, stdout=subprocess.DEVNULL)
    # Files land in "{code_GetInstallDir}" (Zed.exe, bin/, conpty.dll, x64/) and
    # "{app}" (tools/, appx/); Zed installs both into the same folder.
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    for sub in ("{code_GetInstallDir}", "{app}"):
        src = staging / sub
        if src.is_dir():
            shutil.copytree(src, out, dirs_exist_ok=True)
    shutil.rmtree(staging, ignore_errors=True)
    if not exe.is_file():
        raise SystemExit(f"Zed.exe not found after unpacking {installer}")
    return exe


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--force", action="store_true", help="re-extract even if already present")
    print(ensure_zed(force=ap.parse_args().force))
    return 0


if __name__ == "__main__":
    sys.exit(main())
