"""Finding and starting Zed for `west zed open`."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from . import actions, generate
from . import workspace as ws

FLATPAK_ID = "dev.zed.Zed"

def zed_candidates() -> List[Path]:
    """Usual install locations, for when no Zed CLI is on PATH."""
    if ws.IS_WINDOWS:
        local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return [local / "Programs" / "Zed" / "bin" / "zed.exe", local / "Programs" / "Zed" / "Zed.exe"]
    if sys.platform == "darwin":
        return [Path("/Applications/Zed.app/Contents/MacOS/cli"),
                Path.home() / "Applications" / "Zed.app" / "Contents" / "MacOS" / "cli"]
    return [Path.home() / ".local" / "bin" / "zed"]


def find_zed(topdir: Path, override: Optional[str] = None) -> List[str]:
    """Command that opens paths in Zed.

    Order: --zed, $WEST_ZED_EXE, `west config zed.path`, `zed`/`zeditor` on PATH, usual install
    locations (Windows installer, macOS app bundle, Linux install script), then Flatpak.
    """
    explicit = override or os.environ.get("WEST_ZED_EXE") or actions.west_config_get(topdir, "zed.path")
    if explicit:
        return [explicit]
    for name in ("zed", "zeditor"):  # some Linux packages call the CLI zeditor
        found = shutil.which(name)
        if found:
            return [found]
    for cand in zed_candidates():
        if cand.is_file():
            return [str(cand)]
    flatpak = shutil.which("flatpak") if sys.platform.startswith("linux") else None
    if flatpak and subprocess.run([flatpak, "info", FLATPAK_ID], stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL).returncode == 0:
        return [flatpak, "run", FLATPAK_ID]
    raise actions.ActionError(
        "could not find Zed. Put its `zed` CLI on PATH, or run `west config zed.path <path to zed>`.")


def needs_init(root: Path) -> bool:
    """True if .zed/tasks.json has no west-zed tasks, or they run a different Python/helper.

    The second case happens after moving the workspace or recreating its venv.
    """
    try:
        tasks = generate.load_jsonc(root / ".zed" / "tasks.json", [])
    except ValueError:
        return True
    ours = [t for t in tasks if isinstance(t, dict) and generate._is_ours(t, generate.LABEL_PREFIX)]
    return ours != generate.make_tasks()


def open_in_zed(cmd: List[str], paths: List[Path]) -> None:
    """Start Zed without tying it to this terminal."""
    argv = [*cmd, *(str(p) for p in paths)]
    print(f"$ {' '.join(argv)}", flush=True)
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if ws.IS_WINDOWS:
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kw["start_new_session"] = True
    try:
        subprocess.Popen(argv, **kw)
    except OSError as e:
        raise actions.ActionError(f"could not start Zed ({argv[0]}): {e}") from None
