"""Discovery of west workspace, Zephyr app, build directory, toolchain and runner facts.

Stdlib only (PyYAML is used when available, with a small fallback parser),
so the Zed tasks can run it with the workspace venv's interpreter without
importing west.
"""

from __future__ import annotations

import configparser
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

IS_WINDOWS = sys.platform == "win32"

# Default `west debugserver` GDB ports per runner.
RUNNER_GDB_PORTS = {
    "openocd": 3333,
    "pyocd": 3333,
    "linkserver": 3333,
    "jlink": 2331,
    "stm32cubeprogrammer": 61234,
}


def find_topdir(start: Path) -> Optional[Path]:
    """Return the west workspace topdir (the parent of `.west/`), searching upward."""
    start = start.resolve()
    for d in [start, *start.parents]:
        if (d / ".west" / "config").is_file():
            return d
    return None


def find_app_dir(path: Path, topdir: Optional[Path] = None) -> Optional[Path]:
    """Nearest ancestor of `path` (inclusive) that looks like a Zephyr application.

    A Zephyr app has a CMakeLists.txt and a prj.conf. Stops at the topdir.
    """
    path = path.resolve()
    if path.is_file():
        path = path.parent
    for d in [path, *path.parents]:
        if (d / "CMakeLists.txt").is_file() and (d / "prj.conf").is_file():
            return d
        if topdir is not None and d == topdir:
            break
    return None


def read_west_config(topdir: Path) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    cfg.read(topdir / ".west" / "config", encoding="utf-8")
    return cfg


def zephyr_base(topdir: Path) -> Optional[Path]:
    env = os.environ.get("ZEPHYR_BASE")
    if env:
        return Path(env)
    cfg = read_west_config(topdir)
    base = cfg.get("zephyr", "base", fallback=None)
    if base:
        return topdir / base
    return topdir / "zephyr"


def find_venv_python(start: Path) -> Optional[Path]:
    """Find a `.venv` interpreter in `start` or any ancestor."""
    rel = Path("Scripts/python.exe") if IS_WINDOWS else Path("bin/python")
    start = start.resolve()
    for d in [start, *start.parents]:
        cand = d / ".venv" / rel
        if cand.is_file():
            return cand
    return None


def venv_dir() -> Optional[Path]:
    """The venv of the running interpreter, if any."""
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        return Path(sys.prefix)
    return None


def venv_scripts_dir() -> Path:
    base = venv_dir() or Path(sys.prefix)
    return base / ("Scripts" if IS_WINDOWS else "bin")


# --------------------------------------------------------------------------
# Build directory facts


def parse_cmake_cache(path: Path) -> dict:
    out = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line or line.startswith(("#", "//")):
            continue
        m = re.match(r"^([^:=]+)(?::[^=]*)?=(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _load_yaml(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # west depends on PyYAML, so this is normally available

        return yaml.safe_load(text) or {}
    except ImportError:
        return _mini_yaml(text)


def _mini_yaml(text: str) -> dict:
    """Very small parser for the subset of YAML used by runners.yaml."""
    data: dict = {}
    section = None
    sub = None
    for raw in text.splitlines():
        line = raw.split(" #")[0].rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        s = line.strip()
        if indent == 0 and not s.startswith("- "):
            k, _, v = s.partition(":")
            v = v.strip()
            if v:
                data[k] = v
                section = None
            else:
                section = k
                data[k] = None
            sub = None
        elif s.startswith("- ") and section:
            item = s[2:].strip()
            if sub is not None:
                data[section].setdefault(sub, []).append(item)
            else:
                if data[section] is None:
                    data[section] = []
                data[section].append(item)
        elif section:
            k, _, v = s.partition(":")
            if data[section] is None:
                data[section] = {}
            if v.strip():
                data[section][k] = v.strip()
                sub = None
            else:
                sub = k
                data[section][k] = []
    return data


@dataclass
class BuildInfo:
    build_dir: Path
    board: Optional[str] = None
    runners: list = field(default_factory=list)
    flash_runner: Optional[str] = None
    debug_runner: Optional[str] = None
    runner_args: dict = field(default_factory=dict)
    gdb: Optional[Path] = None
    elf: Optional[Path] = None
    sdk_dir: Optional[Path] = None
    compiler: Optional[Path] = None
    sysbuild_app: Optional[str] = None

    @property
    def configured(self) -> bool:
        return self.runners_yaml is not None

    @property
    def runners_yaml(self) -> Optional[Path]:
        for p in self._candidate_dirs():
            y = p / "zephyr" / "runners.yaml"
            if y.is_file():
                return y
        return None

    def _candidate_dirs(self):
        if self.sysbuild_app:
            yield self.build_dir / self.sysbuild_app
        yield self.build_dir

    @property
    def is_esp32(self) -> bool:
        return "esp32" in self.runners or bool(self.board and "esp32" in self.board.lower())

    def gdb_init_commands(self, runner: Optional[str] = None) -> List[str]:
        """`--gdb-init` commands the debug runner would pass to GDB (from runners.yaml)."""
        args = self.runner_args.get(runner or self.debug_runner or "", []) or []
        cmds = []
        for i, a in enumerate(args):
            if a == "--gdb-init" and i + 1 < len(args):
                cmds.append(args[i + 1])
            elif a.startswith("--gdb-init="):
                cmds.append(a.split("=", 1)[1])
        return cmds

    def gdb_port(self, runner: Optional[str] = None) -> int:
        runner = runner or self.debug_runner
        args = self.runner_args.get(runner or "", []) or []
        for i, a in enumerate(args):
            if a.startswith("--gdb-port="):
                return int(a.split("=", 1)[1])
            if a == "--gdb-port" and i + 1 < len(args):
                return int(args[i + 1])
        return RUNNER_GDB_PORTS.get(runner or "", 3333)


def load_build_info(build_dir: Path) -> BuildInfo:
    info = BuildInfo(build_dir=build_dir)
    cache = parse_cmake_cache(build_dir / "CMakeCache.txt")
    # Sysbuild: the top-level cache names the default app image.
    app_image = cache.get("SYSBUILD_MAIN_APP") or cache.get("APP_DIR_NAME")
    if cache.get("SYSBUILD") in ("True", "ON", "1") or (build_dir / "domains.yaml").is_file():
        domains = build_dir / "domains.yaml"
        if domains.is_file():
            d = _load_yaml(domains)
            info.sysbuild_app = d.get("default") or app_image
        if info.sysbuild_app:
            cache = parse_cmake_cache(build_dir / info.sysbuild_app / "CMakeCache.txt") or cache

    info.board = cache.get("BOARD") or cache.get("CACHED_BOARD")
    if cache.get("ZEPHYR_SDK_INSTALL_DIR"):
        info.sdk_dir = Path(cache["ZEPHYR_SDK_INSTALL_DIR"])
    if cache.get("CMAKE_C_COMPILER"):
        info.compiler = Path(cache["CMAKE_C_COMPILER"])
    gdb = cache.get("CMAKE_GDB")
    if gdb:
        info.gdb = Path(gdb)

    ry = info.runners_yaml
    if ry is not None:
        y = _load_yaml(ry)
        info.runners = list(y.get("runners") or [])
        info.flash_runner = y.get("flash-runner")
        info.debug_runner = y.get("debug-runner")
        info.runner_args = dict(y.get("args") or {})
        conf = y.get("config") or {}
        if conf.get("gdb"):
            info.gdb = Path(conf["gdb"])
        elf = conf.get("elf_file")
        if elf:
            info.elf = ry.parent / elf
    if info.elf is None:
        base = build_dir / info.sysbuild_app if info.sysbuild_app else build_dir
        info.elf = base / "zephyr" / "zephyr.elf"
    return info


# --------------------------------------------------------------------------
# GDB with Python (needed for GDB's DAP interpreter)


def gdb_py_for(gdb: Optional[Path]) -> Optional[Path]:
    """Return the Python-enabled sibling (`*-gdb-py`) of a Zephyr SDK gdb."""
    if gdb is None:
        return None
    name = gdb.name
    if "-gdb-py" in name:
        return gdb
    stem, ext = (name[:-4], ".exe") if name.lower().endswith(".exe") else (name, "")
    cand = gdb.with_name(f"{stem}-py{ext}")
    return cand if cand.is_file() else None


def gdb_python_dll(gdb_py: Path) -> Optional[str]:
    """Name of the pythonXY.dll a Windows gdb-py links against (e.g. 'python312.dll')."""
    try:
        data = gdb_py.read_bytes()
    except OSError:
        return None
    m = re.search(rb"python3\d+\.dll", data, re.IGNORECASE)
    return m.group(0).decode().lower() if m else None


def python_home_with_dll(dll: str) -> Optional[Path]:
    """Find a Python installation directory containing `dll` (e.g. python312.dll).

    Checks the running interpreter's base installation first (for a uv venv
    this is the managed CPython), then PATH.
    """
    cands = [Path(getattr(sys, "base_prefix", sys.prefix)), Path(sys.prefix)]
    for p in os.environ.get("PATH", "").split(os.pathsep):
        if p:
            cands.append(Path(p))
    for c in cands:
        if (c / dll).is_file():
            return c
    return None


def gdb_env(gdb_py: Path) -> dict:
    """Environment needed to run a Windows gdb-py (its Python DLL + stdlib)."""
    if not IS_WINDOWS:
        return {}
    dll = gdb_python_dll(gdb_py)
    if not dll:
        return {}
    home = python_home_with_dll(dll)
    if home is None:
        return {}
    sysroot = os.environ.get("SystemRoot", r"C:\WINDOWS")
    return {
        "PYTHONHOME": str(home),
        "PATH": os.pathsep.join([str(home), str(Path(sysroot) / "System32"), sysroot]),
    }


def gdb_dap_problem(gdb_py: Optional[Path], gdb: Optional[Path]) -> Optional[str]:
    """Human-readable reason GDB DAP debugging won't work, or None."""
    if gdb_py is None:
        if gdb is None:
            return "no GDB found for this build"
        return f"no Python-enabled GDB next to {gdb.name}; GDB's DAP mode needs gdb-py (Zephyr SDK >= 1.0)"
    if IS_WINDOWS:
        dll = gdb_python_dll(gdb_py)
        if dll and python_home_with_dll(dll) is None:
            return f"{gdb_py.name} needs {dll}; install that Python version (e.g. `uv python install 3.{dll[7:-4]}`)"
    return None


def to_posix(p) -> str:
    """Forward-slash path string (accepted everywhere, JSON friendly)."""
    return str(p).replace("\\", "/")


# Runner `--gdb-init` commands are written for `west debug`'s own GDB session:
# connect, reset/halt, `thb main`, then the user continues. Zed's GDB DAP
# attach can't run them itself (its `attach` returns before an async
# `continue` stops). So west-zed runs them in a short batch GDB right
# after the debugserver starts (see actions.prime_target), and Zed's GDB
# attaches afterwards.
_RUN_TO_RE = re.compile(r"^(thb|tbreak|tb)\b")
_RESET_RE = re.compile(r"^(mon|monitor)\s+reset\b")
_NOT_FOR_PRIME = re.compile(r"^(break|b|hb|c|continue|run|r|load|file|target)\b")


def prime_commands(info: BuildInfo, run_to_main: bool, runner: Optional[str] = None) -> List[str]:
    """GDB commands (after `target remote`) that put the target in a debuggable state.

    run_to_main=True: the runner's full init (reset halt, thb main) + continue,
    leaving the target halted at main. False: init minus reset/run-to, so the
    target just keeps running (GDB disconnects/detaches afterwards).
    """
    cmds = []
    has_run_to = False
    for c in info.gdb_init_commands(runner):
        c = c.strip()
        if not c or c.startswith("set ") or _NOT_FOR_PRIME.match(c):
            continue
        if _RUN_TO_RE.match(c) or _RESET_RE.match(c):
            if not run_to_main:
                continue
            has_run_to = has_run_to or bool(_RUN_TO_RE.match(c))
        cmds.append(c)
    if run_to_main and has_run_to:
        cmds.append("continue")
    return cmds


def reset_halt_commands(info: BuildInfo, runner: Optional[str] = None) -> List[str]:
    """GDB commands (after `target remote`) that reset the target and leave it halted
    before it runs any code, so a serial monitor can attach without missing output.

    The runner's init minus run-to-main; a default reset if the runner has none.
    """
    cmds = [c for c in prime_commands(info, run_to_main=True, runner=runner)
            if c != "continue" and not _RUN_TO_RE.match(c)]
    if not any(_RESET_RE.match(c) for c in cmds):
        # J-Link's GDB server halts after `monitor reset`; `reset halt` is OpenOCD/pyOCD.
        cmds.append("monitor reset" if (runner or info.debug_runner) == "jlink" else "monitor reset halt")
    return cmds


def resume_commands(info: BuildInfo, runner: Optional[str] = None) -> List[str]:
    """GDB commands that let a halted target run and leave it running.

    `detach` alone doesn't resume a target that was already halted when GDB
    connected (OpenOCD leaves it halted), so resume explicitly first.
    """
    go = "monitor go" if (runner or info.debug_runner) == "jlink" else "monitor resume"
    return [go, "detach"]


def _dts_path(info: BuildInfo) -> Optional[Path]:
    for d in ([info.elf.parent] if info.elf else []) + [p / "zephyr" for p in info._candidate_dirs()]:
        if (d / "zephyr.dts").is_file():
            return d / "zephyr.dts"
    return None


def console_baud(info: BuildInfo, default: int = 115200) -> int:
    """`current-speed` of the `zephyr,console` node in the built devicetree."""
    p = _dts_path(info)
    if p is None:
        return default
    text = p.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"zephyr,console\s*=\s*&([\w-]+)\s*;", text)
    if not m:
        return default
    node = re.search(r"(?m)^\s*(?:[\w-]+:\s*)*" + re.escape(m.group(1)) + r":\s*[^{;]*\{", text)
    if not node:
        return default
    # The node's own properties come before its first child node or its end.
    body = text[node.end():]
    end = re.search(r"\{|\};", body)
    speed = re.search(r"current-speed\s*=\s*<\s*(0x[0-9a-fA-F]+|\d+)\s*>", body[:end.start() if end else None])
    return int(speed.group(1), 0) if speed else default


def gdb_set_commands(info: BuildInfo, runner: Optional[str] = None) -> List[str]:
    return [c.strip() for c in info.gdb_init_commands(runner) if c.strip().startswith("set ")]


def gdbinit_text(info: BuildInfo, runner: Optional[str] = None) -> str:
    """GDB script for Zed's DAP session: only the runner's `set` options."""
    lines = ["# generated by west-zed from runners.yaml; regenerated on each debug start",
             *gdb_set_commands(info, runner)]
    return "\n".join(lines) + "\n"
