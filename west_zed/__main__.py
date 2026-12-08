"""CLI: python -m west_zed <command> [--root DIR] [--file FILE] ...

The same commands are available as `west zed <command>` (see west_command.py).
`open` and `init` are for users; the rest are what the generated Zed tasks call.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from . import actions, launch, project
from . import workspace as ws


def add_context_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--root", help="Zed project folder, where .zed/ goes (default: cwd)")
    p.add_argument("--file", help="active file; its Zephyr app is used")
    p.add_argument("--app", help="Zephyr application directory")
    p.add_argument("-d", "--build-dir", help="build directory (default: <app>/build)")


def add_init_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--force", action="store_true", help="overwrite an unmanaged .clangd")
    p.add_argument("--no-configure", action="store_true", help="don't run CMake when runners.yaml is missing")


def add_monitor_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--port", help="serial port (default: `west config zed.port`, else detected)")
    p.add_argument("--baud", type=int, help="baud rate (default: `west config zed.baud`, else the "
                                            "console's current-speed in the devicetree)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="west zed", description="Zephyr west integration for the Zed editor")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("open", help="set up the Zed project files if needed, then open the folder in Zed")
    p.add_argument("folder", nargs="?", help="folder to open (default: cwd)")
    p.add_argument("--app", help="Zephyr application directory")
    p.add_argument("-d", "--build-dir", help="build directory (default: <app>/build)")
    p.add_argument("--init", action="store_true", help="regenerate the project files even if they look current")
    p.add_argument("--zed", help="Zed CLI to run (default: $WEST_ZED_EXE, `west config zed.path`, then PATH)")
    add_init_args(p)

    p = sub.add_parser("init", help="write the .zed/ tasks, debug and settings files")
    add_context_args(p)
    add_init_args(p)

    p = sub.add_parser("build", help="west build for the active app")
    add_context_args(p)
    p.add_argument("-p", "--pristine", action="store_true")
    p.add_argument("-t", "--target")
    p.add_argument("--cmake-only", action="store_true")

    p = sub.add_parser("flash", help="west flash for the active app")
    add_context_args(p)
    p.add_argument("-r", "--runner")
    p.add_argument("--rebuild", action="store_true", help="build first (default: --no-rebuild)")

    p = sub.add_parser("run", help="build, flash and open the serial console (or run, for native_sim/qemu) "
                                   "the active app")
    add_context_args(p)
    add_monitor_args(p)
    p.add_argument("--no-monitor", action="store_true", help="just build and flash")

    p = sub.add_parser("monitor", help="open the board's serial console")
    add_context_args(p)
    add_monitor_args(p)
    p.add_argument("--reset", action="store_true",
                   help="reset the board and attach before it runs (needs a debug probe)")

    p = sub.add_parser("debugserver", help="run west debugserver")
    add_context_args(p)
    p.add_argument("-r", "--runner")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--foreground", action="store_true", help="run in this terminal")
    g.add_argument("--stop", action="store_true", help="stop a background debugserver")

    p = sub.add_parser("prepare-debug", help="build, flash, stage ELF and start a background debugserver")
    add_context_args(p)
    p.add_argument("-r", "--runner")
    p.add_argument("--no-build", action="store_true")
    p.add_argument("--no-flash", action="store_true")
    return ap


def _ctx(a, root: Optional[str] = None):
    return actions.resolve_context(root=root or getattr(a, "root", None), file=getattr(a, "file", None),
                                   app=a.app, build_dir=a.build_dir)


def cmd_init(a, root: Optional[str] = None) -> None:
    try:
        ctx = _ctx(a, root)
    except actions.NoAppError:
        project.init_without_app(Path(root or a.root or ".").resolve())
        return
    for w in project.init(ctx, configure=not a.no_configure, force=a.force):
        print(f"warning: {w}", file=sys.stderr)


def cmd_open(a) -> None:
    root = Path(a.folder or ".").resolve()
    if not root.is_dir():
        raise actions.ActionError(f"{root} is not a folder")
    topdir = ws.find_topdir(root)
    if topdir is None:
        raise actions.ActionError(f"{root} is not inside a west workspace (no .west/ found)")
    zed = launch.find_zed(topdir, a.zed)  # before init, so a missing Zed fails fast
    if a.init or a.app or launch.needs_init(root):
        cmd_init(a, str(root))
    else:
        print(f"{root / '.zed'} is up to date (use --init to regenerate)")
    launch.open_in_zed(zed, [root])


def main(argv: Optional[List[str]] = None) -> int:
    a = build_parser().parse_args(argv)
    try:
        if a.cmd == "open":
            cmd_open(a)
        elif a.cmd == "init":
            cmd_init(a)
            print(f"Now open {Path(a.root or '.').resolve()} in Zed (or use `west zed open` next time).")
        elif a.cmd == "build":
            ctx = _ctx(a)
            actions.build(ctx, pristine=a.pristine, cmake_only=a.cmake_only, target=a.target)
            project.refresh(ctx)
        elif a.cmd == "flash":
            ctx = _ctx(a)
            actions.flash(ctx, runner=a.runner, rebuild=a.rebuild)
            project.refresh(ctx)
        elif a.cmd == "run":
            ctx = _ctx(a)
            actions.run_app(ctx)
            project.refresh(ctx)
            info = ws.load_build_info(ctx.build_dir)
            if info.flash_runner and not a.no_monitor:
                actions.run_monitor(ctx, port=a.port, baud=a.baud, from_reset=True)
        elif a.cmd == "monitor":
            actions.run_monitor(_ctx(a), port=a.port, baud=a.baud, from_reset=a.reset)
        elif a.cmd == "debugserver":
            ctx = _ctx(a)
            if a.stop:
                if not actions.stop_debugserver(ctx):
                    print("no background debugserver running")
            elif a.foreground:
                info = ws.load_build_info(ctx.build_dir)
                actions.stop_debugserver(ctx)
                actions.run(actions.west_cmd(*actions.debugserver_args(ctx, info, a.runner)), cwd=ctx.app)
            else:
                actions.stage_elf(ctx)
                actions.start_debugserver(ctx, runner=a.runner)
        elif a.cmd == "prepare-debug":
            project.prepare_debug(_ctx(a), runner=a.runner, do_build=not a.no_build, do_flash=not a.no_flash)
    except actions.ActionError as e:
        print(f"west-zed: error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
