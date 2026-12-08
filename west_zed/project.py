"""Setting up and refreshing the Zed project files.

`west zed init` is the entry point: the user runs it once, before opening the
folder in Zed. After that every build/flash/debug task calls `refresh()`, so
the files follow the app and board that were built last (a new app gets its
.clangd, a board change updates the GDB path and port in debug.json).
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, List, Optional

from . import actions, generate
from . import workspace as ws

Log = Callable[[str], None]


def init(ctx: actions.Context, configure: bool = True, force: bool = False, log: Optional[Log] = None) -> List[str]:
    """Configure the app if needed and write all Zed files for it."""
    say = log or print
    info = ws.load_build_info(ctx.build_dir)
    if not info.configured and configure:
        say(f"{ctx.build_dir} has no runners.yaml; running CMake to generate it")
        actions.build(ctx, cmake_only=True, log=log)
        info = ws.load_build_info(ctx.build_dir)
    if info.is_esp32:
        actions.ensure_openocd_esp32(log)
    warnings = generate.generate(ctx, force=force)
    say(f"wrote Zed config for {ctx.app} (build dir {ctx.build_dir}) into {ctx.root / '.zed'}")
    return warnings


def init_without_app(root: Path, log: Optional[Log] = None) -> None:
    """Write the tasks and settings only, for a root with no app chosen yet.

    The tasks act on the app of the active file, and the first build writes
    debug.json and the app's .clangd.
    """
    say = log or print
    generate.generate_common(root)
    say(f"wrote Zed tasks and settings into {root / '.zed'}")
    say("no app chosen yet: open a file in your app and run the `west: build` task "
        "to set up debugging and clangd (or pass --app DIR)")


def refresh(ctx: actions.Context, log: Optional[Log] = None) -> bool:
    """Regenerate the Zed files after a build. Never fails the calling task.

    Returns True if existing debug scenarios changed (not when they were just created).
    """
    say = log or print
    before = generate.our_debug_entries(ctx.root)
    try:
        for w in generate.generate(ctx):
            say(f"west-zed: warning: {w}")
    except Exception as e:  # noqa: BLE001 - the build itself succeeded
        say(f"west-zed: warning: could not update the Zed config: {e}")
        return False
    return bool(before) and generate.our_debug_entries(ctx.root) != before


def prepare_debug(ctx: actions.Context, runner: Optional[str] = None, do_build: bool = True,
                  do_flash: bool = True) -> None:
    """The build step of the debug scenarios: build, flash, refresh, then start the debugserver."""
    if do_build:
        actions.build(ctx)
    if do_flash:
        actions.flash(ctx, rebuild=False)
    if refresh(ctx):
        # Zed read the scenario (GDB path, port) before running this task, so
        # this session would use the old one.
        info = ws.load_build_info(ctx.build_dir)
        raise actions.ActionError(
            f"the debug configuration changed (board {info.board or '?'}) and .zed/debug.json was updated. "
            "Start debugging again to use it.")
    actions.prepare_debug(ctx, runner=runner, do_build=False, do_flash=False, run_to_main=do_flash)
