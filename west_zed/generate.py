"""Generate / merge Zed project files: .zed/tasks.json, .zed/debug.json, .zed/settings.json, <app>/.clangd."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import List, Optional, Tuple

from . import workspace as ws
from .actions import Context, write_gdbinit

TAG = "west-zed"
LABEL_PREFIX = "west: "
DEBUG_PREFIX = "Zephyr: "
CLANGD_MARKER = "# managed by west-zed"

# GCC flags clang rejects. Only exact flags: wildcards like -m* would also
# strip -mcpu/-march and break CMSIS / arch headers.
CLANG_REMOVE_FLAGS = [
    "-fno-printf-return-value",
    "-fno-reorder-functions",
    "-mfp16-format=ieee",
    "-fno-freestanding",
    "--param=*",
    # Xtensa (ESP32) GCC options
    "-mlongcalls",
    "-mtext-section-literals",
    "-fstrict-volatile-bitfields",
    "-fno-tree-switch-conversion",
    "-mfix-esp32-psram-cache-issue",
    "-mabi-calls",
]

# Zed has no extension dependencies; `auto_install_extensions` in the project
# settings is the closest thing. `ini` highlights prj.conf and other .conf
# fragments (`CONFIG_FOO=y` is ini key=value syntax); `kconfig` only handles
# Kconfig files.
RECOMMENDED_EXTENSIONS = {"devicetree": True, "kconfig": True, "ini": True, "neocmake": True}

# Extra `file_types` for the recommended extensions' languages. The ini
# extension already claims *.conf.
FILE_TYPES = {"ini": ["*_defconfig"]}


# --------------------------------------------------------------------------
# JSON with comments (Zed's settings format)


def strip_jsonc(text: str) -> str:
    out = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
        elif c == '"':
            in_str = True
            out.append(c)
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    # trailing commas
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def load_jsonc(path: Path, default):
    if not path.is_file():
        return default
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return default
    return json.loads(strip_jsonc(text))


def write_json(path: Path, data) -> None:
    """Write `data` as JSON, leaving the file alone if it wouldn't change.

    Builds refresh these files every time; rewriting identical content would
    make Zed reload tasks and restart language servers for nothing.
    """
    text = json.dumps(data, indent=2) + "\n"
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --------------------------------------------------------------------------
# Content


def helper_invocation() -> Tuple[str, List[str], dict]:
    """(command, leading args, env) that run this package with the venv's python."""
    pkg_parent = Path(__file__).resolve().parent.parent
    return ws.to_posix(sys.executable), ["-m", "west_zed"], {"PYTHONPATH": ws.to_posix(pkg_parent)}


def _is_ours(entry: dict, prefix: str) -> bool:
    return TAG in (entry.get("tags") or []) or str(entry.get("label", "")).startswith(prefix)


def _task_parts() -> Tuple[str, List[str], dict, List[str]]:
    cmd, lead, env = helper_invocation()
    return cmd, lead, env, ["--root", "$ZED_WORKTREE_ROOT", "--file", "${ZED_FILE:.}"]


def make_tasks() -> List[dict]:
    """The tasks in the picker. Deliberately few: anything else is plain `west`."""
    cmd, lead, env, file_args = _task_parts()

    def task(label: str, sub: List[str], **extra) -> dict:
        t = {
            "label": LABEL_PREFIX + label,
            "command": cmd,
            "args": [*lead, *sub, *file_args],
            "env": env,
            "cwd": "$ZED_WORKTREE_ROOT",
            "tags": [TAG],
        }
        t.update(extra)
        return t

    return [
        task("build", ["build"]),
        task("build (pristine)", ["build", "--pristine"]),
        task("run", ["run"]),
    ]


def _prepare_debug_task() -> dict:
    """Inline build step of the debug scenario, so it doesn't clutter the task picker."""
    cmd, lead, env, file_args = _task_parts()
    return {
        "label": LABEL_PREFIX + "prepare debug",
        "command": cmd,
        "args": [*lead, "prepare-debug", *file_args],
        "env": env,
        "cwd": "$ZED_WORKTREE_ROOT",
    }


def make_debug(info: ws.BuildInfo, gdbinit: Path) -> Tuple[List[dict], Optional[str]]:
    gdb_py = ws.gdb_py_for(info.gdb)
    problem = ws.gdb_dap_problem(gdb_py, info.gdb)
    port = info.gdb_port()
    base = {
        "adapter": "GDB",
        "request": "attach",
        "program": "$ZED_WORKTREE_ROOT/.zed/west-zed/zephyr.elf",
        "target": f"localhost:{port}",
        "cwd": "$ZED_WORKTREE_ROOT",
        "gdb_args": ["-i=dap", "-x", ws.to_posix(gdbinit)],
    }
    if gdb_py is not None:
        base["gdb_path"] = ws.to_posix(gdb_py)
        env = ws.gdb_env(gdb_py)
        if env:
            base["env"] = env
    board = f" ({info.board})" if info.board else ""
    return [
        {"label": f"{DEBUG_PREFIX}debug{board}", "build": _prepare_debug_task(), **base},
    ], problem


def query_driver(info: ws.BuildInfo) -> Optional[str]:
    # Prefer the whole SDK: it stays valid when the board (and so the
    # toolchain) changes. clangd's globs let `*` match `/` too.
    if info.sdk_dir is not None:
        return ws.to_posix(info.sdk_dir) + "/**/bin/*"
    if info.compiler is not None:
        # e.g. C:/toolchain/bin/arm-none-eabi-gcc.exe -> <bindir>/*
        return ws.to_posix(info.compiler.parent) + "/*"
    return None


def merge_list(existing: list, ours: List[dict], prefix: str) -> list:
    kept = [e for e in existing if not (isinstance(e, dict) and _is_ours(e, prefix))]
    return kept + ours


def update_settings(path: Path, info: Optional[ws.BuildInfo]) -> None:
    s = load_jsonc(path, {})
    qd = query_driver(info) if info is not None else None
    if qd:
        clangd = s.setdefault("lsp", {}).setdefault("clangd", {}).setdefault("binary", {})
        args = [a for a in clangd.get("arguments", []) if not a.startswith("--query-driver=")]
        args.insert(0, f"--query-driver={qd}")
        clangd["arguments"] = args
    aie = s.setdefault("auto_install_extensions", {})
    for k, v in RECOMMENDED_EXTENSIONS.items():
        aie.setdefault(k, v)
    ft = s.setdefault("file_types", {})
    for lang, globs in FILE_TYPES.items():
        have = ft.setdefault(lang, [])
        have.extend(g for g in globs if g not in have)
    write_json(path, s)


def clangd_text(build_dir: Path, app: Path) -> str:
    try:
        rel = build_dir.relative_to(app)
        db = ws.to_posix(rel)
    except ValueError:
        db = ws.to_posix(build_dir)
    lines = [CLANGD_MARKER, "CompileFlags:", f"  CompilationDatabase: {db}", "  Remove:"]
    lines += [f"    - \"{f}\"" for f in CLANG_REMOVE_FLAGS]
    lines += ["Diagnostics:", "  Suppress: [\"drv_unknown_argument\", \"drv_unsupported_opt_for_target\"]", ""]
    return "\n".join(lines)


def write_clangd(app: Path, build_dir: Path, force: bool = False) -> bool:
    p = app / ".clangd"
    if p.is_file() and not force:
        if not p.read_text(encoding="utf-8").startswith(CLANGD_MARKER):
            return False
    p.write_text(clangd_text(build_dir, app), encoding="utf-8")
    return True


def generate_common(root: Path, info: Optional[ws.BuildInfo] = None) -> None:
    """Write/merge the files that don't depend on an app: tasks.json and settings.json."""
    zed = root / ".zed"
    tasks_p = zed / "tasks.json"
    write_json(tasks_p, merge_list(load_jsonc(tasks_p, []), make_tasks(), LABEL_PREFIX))
    update_settings(zed / "settings.json", info)


def our_debug_entries(root: Path) -> List[dict]:
    """The west-zed debug scenarios currently in .zed/debug.json."""
    try:
        entries = load_jsonc(root / ".zed" / "debug.json", [])
    except ValueError:
        return []
    return [e for e in entries if isinstance(e, dict) and _is_ours(e, DEBUG_PREFIX)]


def generate(ctx: Context, force: bool = False) -> List[str]:
    """Write/merge all Zed files. Returns warnings to surface to the user."""
    warnings: List[str] = []
    zed = ctx.root / ".zed"
    info = ws.load_build_info(ctx.build_dir)
    generate_common(ctx.root, info)

    debug_p = zed / "debug.json"
    debug, problem = make_debug(info, write_gdbinit(ctx, info))
    write_json(debug_p, merge_list(load_jsonc(debug_p, []), debug, DEBUG_PREFIX))
    if problem:
        warnings.append(f"debugging: {problem}")

    if not write_clangd(ctx.app, ctx.build_dir, force):
        warnings.append(f"{ctx.app / '.clangd'} exists and is not managed by west-zed; left untouched")
    return warnings
