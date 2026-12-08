"""west build / flash / debugserver actions, resolved relative to a Zephyr app."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from . import monitor as mon
from . import supervise
from . import workspace as ws

Log = Callable[[str], None]


def _print(msg: str) -> None:
    print(msg, flush=True)


class ActionError(RuntimeError):
    pass


class NoAppError(ActionError):
    """Inside a west workspace, but no Zephyr app could be chosen."""


# --------------------------------------------------------------------------
# Context: which app / build dir an action applies to


@dataclass
class Context:
    root: Path  # Zed worktree root (where .zed/ lives)
    topdir: Path  # west workspace topdir
    app: Path
    build_dir: Path

    @property
    def state_dir(self) -> Path:
        return self.root / ".zed" / "west-zed"


def _state_file(root: Path) -> Path:
    return root / ".zed" / "west-zed" / "state.json"


def load_state(root: Path) -> dict:
    try:
        return json.loads(_state_file(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(root: Path, **kw) -> None:
    st = load_state(root)
    st.update({k: v for k, v in kw.items() if v is not None})
    f = _state_file(root)
    f.parent.mkdir(parents=True, exist_ok=True)
    (f.parent / ".gitignore").write_text("*\n", encoding="utf-8")
    f.write_text(json.dumps(st, indent=2), encoding="utf-8")


def _app_search_root(root: Path, topdir: Path) -> Optional[Path]:
    """Where to look for a single app when nothing else says which one to use.

    Searching the whole topdir would walk Zephyr and every module (hundreds of
    samples). At the topdir, look in the manifest repo instead (where apps
    live in a T3 workspace), unless the manifest repo is Zephyr itself.
    """
    if root != topdir:
        return root
    rel = ws.read_west_config(topdir).get("manifest", "path", fallback=None)
    if not rel:
        return None
    manifest = (topdir / rel).resolve()
    base = ws.zephyr_base(topdir)
    if not manifest.is_dir() or (base is not None and manifest == base.resolve()):
        return None
    return manifest


def resolve_context(
    root: Optional[str] = None,
    file: Optional[str] = None,
    app: Optional[str] = None,
    build_dir: Optional[str] = None,
) -> Context:
    """Work out (root, topdir, app, build_dir) from the active file.

    Falls back to the last app used from this Zed root, then to a single
    app found under the root.
    """
    root_p = Path(root or os.getcwd()).resolve()
    topdir = ws.find_topdir(root_p) or ws.find_topdir(Path(file or ".").resolve())
    if topdir is None:
        raise ActionError(f"{root_p} is not inside a west workspace (no .west/ found)")

    app_p: Optional[Path] = Path(app).resolve() if app else None
    if app_p is None and file and file not in (".", ""):
        app_p = ws.find_app_dir(Path(file), topdir)
    if app_p is None:
        last = load_state(root_p).get("app")
        if last and Path(last).is_dir():
            app_p = Path(last)
    if app_p is None:
        app_p = ws.find_app_dir(root_p, topdir)
    if app_p is None:
        search = _app_search_root(root_p, topdir)
        if search is not None:
            apps = sorted(p.parent for p in search.glob("**/prj.conf") if (p.parent / "CMakeLists.txt").is_file()
                          and "external" not in p.parts and "build" not in p.parts)
            if len(apps) == 1:
                app_p = apps[0]
    if app_p is None:
        raise NoAppError("could not tell which Zephyr app to use: open a file inside the app "
                         "(a folder with CMakeLists.txt and prj.conf), or pass --app DIR")

    bd = Path(build_dir) if build_dir else app_p / "build"
    if not bd.is_absolute():
        bd = app_p / bd
    save_state(root_p, app=str(app_p))
    return Context(root=root_p, topdir=topdir, app=app_p, build_dir=bd)


# --------------------------------------------------------------------------
# Running west


def venv_env() -> dict:
    """os.environ as if the workspace venv were activated (runner tools on PATH)."""
    env = dict(os.environ)
    venv = ws.venv_dir()
    if venv is not None:
        scripts = str(ws.venv_scripts_dir())
        paths = env.get("PATH", "").split(os.pathsep)
        if scripts not in paths:
            env["PATH"] = os.pathsep.join([scripts, *paths])
        env["VIRTUAL_ENV"] = str(venv)
        env.pop("PYTHONHOME", None)
    return env


def west_cmd(*args: str) -> List[str]:
    """Run west through the current interpreter (the workspace venv)."""
    return [sys.executable, "-m", "west", *args]


def run(cmd: List[str], cwd: Path, log: Optional[Log] = None, check: bool = True) -> int:
    """Run a command, streaming its output to `log` (or straight to the terminal)."""
    if log is None:
        _print(f"$ {' '.join(cmd)}")
        rc = subprocess.call(cmd, cwd=str(cwd), env=venv_env())
    else:
        log(f"$ {' '.join(cmd)}")
        p = subprocess.Popen(cmd, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, text=True, errors="replace", env=venv_env())
        assert p.stdout is not None
        for line in p.stdout:
            log(line.rstrip())
        rc = p.wait()
    if check and rc != 0:
        raise ActionError(f"command failed with exit code {rc}: {' '.join(cmd)}")
    return rc


def west_config_get(topdir: Path, key: str) -> Optional[str]:
    try:
        out = subprocess.run(west_cmd("config", key), cwd=str(topdir), capture_output=True, text=True,
                             env=venv_env())
    except OSError:
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def build(ctx: Context, pristine: bool = False, cmake_only: bool = False, target: Optional[str] = None,
          extra: Optional[List[str]] = None, log: Optional[Log] = None) -> None:
    if not cmake_only:
        # The running program won't match the new build, and a pristine build
        # deletes the build dir out from under the server.
        stop_debugserver(ctx, log)
    args = ["build", "-d", str(ctx.build_dir)]
    if pristine:
        args += ["-p", "always"]
    if cmake_only:
        args += ["--cmake-only"]
    if target:
        args += ["-t", target]
    args += [str(ctx.app)]
    args += extra or []
    run(west_cmd(*args), cwd=ctx.app, log=log)


def run_app(ctx: Context, log: Optional[Log] = None) -> None:
    """Build, then flash the board, or run the app if the board has no flash runner
    (native_sim, qemu_*: their `run` build target starts the emulator/executable).
    The `run` task then opens the serial console (see run_monitor)."""
    build(ctx, log=log)
    if ws.load_build_info(ctx.build_dir).flash_runner:
        flash(ctx, rebuild=False, log=log)
    else:
        build(ctx, target="run", log=log)


def flash(ctx: Context, runner: Optional[str] = None, rebuild: bool = True, log: Optional[Log] = None) -> None:
    args = ["flash", "-d", str(ctx.build_dir)]
    if runner:
        args += ["-r", runner]
    if not rebuild:
        args += ["--no-rebuild"]
    # A debugserver left over from an earlier session may hold the probe, and a
    # serial monitor the port (some runners flash through it), which makes
    # flashing fail.
    stop_debugserver(ctx, log)
    stop_monitor(ctx, log)
    run(west_cmd(*args), cwd=ctx.app, log=log)


# --------------------------------------------------------------------------
# Espressif OpenOCD


def openocd_esp32_path() -> Optional[Path]:
    exe = "openocd-esp32.exe" if ws.IS_WINDOWS else "openocd-esp32"
    p = ws.venv_scripts_dir() / exe
    if p.is_file():
        return p
    found = shutil.which("openocd-esp32")
    return Path(found) if found else None


def ensure_openocd_esp32(log: Optional[Log] = None) -> Path:
    """Install Espressif's OpenOCD (PyPI `openocd-esp32`) into the venv if missing.

    The OpenOCD bundled with the Zephyr SDK does not support ESP32 chips.
    """
    p = openocd_esp32_path()
    if p is not None:
        return p
    say = log or _print
    say("openocd-esp32 not found; installing it into the workspace venv")
    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "pip", "install", "--python", sys.executable, "openocd-esp32"]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "openocd-esp32"]
    run(cmd, cwd=Path.cwd(), log=log)
    p = openocd_esp32_path()
    if p is None:
        raise ActionError("installed openocd-esp32 but could not find its executable")
    return p


def debugserver_args(ctx: Context, info: ws.BuildInfo, runner: Optional[str], log: Optional[Log] = None) -> List[str]:
    args = ["debugserver", "-d", str(ctx.build_dir)]
    if runner:
        args += ["-r", runner]
    effective = runner or info.debug_runner
    # Respect a user-configured `west config alias.debugserver` (it may
    # already select openocd-esp32 and a custom config).
    if info.is_esp32 and effective == "openocd" and not west_config_get(ctx.topdir, "alias.debugserver"):
        args += ["--openocd", str(ensure_openocd_esp32(log))]
    return args


# --------------------------------------------------------------------------
# Background debugserver


# Kept in .zed/west-zed/, not the build dir: a pristine build empties the build dir,
# which would lose track of a running server (and, on Windows, fail on its open log).
def _pidfile(ctx: Context) -> Path:
    return ctx.state_dir / "debugserver.pid"


def _logfile(ctx: Context) -> Path:
    return ctx.state_dir / "debugserver.log"


def _legacy_pidfile(ctx: Context) -> Path:
    """Where older versions kept the pid file; still checked so an upgrade can stop it."""
    return ctx.build_dir / ".west-zed" / "debugserver.pid"


def _kill_tree(pid: int) -> None:
    if ws.IS_WINDOWS:
        subprocess.call(["taskkill", "/T", "/F", "/PID", str(pid)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        try:
            os.killpg(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


def stop_debugserver(ctx: Context, log: Optional[Log] = None) -> bool:
    stopped = False
    for pf in (_pidfile(ctx), _legacy_pidfile(ctx)):
        if pf.is_file():
            _stop_from_pidfile(pf, log)
            stopped = True
    return stopped


def _stop_from_pidfile(pf: Path, log: Optional[Log]) -> None:
    try:
        pid = int(pf.read_text().strip())
    except ValueError:
        pid = 0
    if pid:
        (log or _print)(f"stopping debugserver (pid {pid})")
        _kill_tree(pid)
    pf.unlink(missing_ok=True)


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) == 0


def start_debugserver(ctx: Context, runner: Optional[str] = None, timeout: float = 30.0,
                      log: Optional[Log] = None) -> int:
    """Start `west debugserver` detached and return once its GDB port accepts connections."""
    say = log or _print
    stop_debugserver(ctx, log)
    info = ws.load_build_info(ctx.build_dir)
    port = info.gdb_port(runner)
    if _port_open(port):
        raise ActionError(f"port {port} is already in use; stop the other GDB server first")

    args = debugserver_args(ctx, info, runner, log) + ["--no-rebuild"]
    cmd = west_cmd(*args)
    lf = _logfile(ctx)
    lf.parent.mkdir(parents=True, exist_ok=True)
    (lf.parent / ".gitignore").write_text("*\n", encoding="utf-8")
    say(f"$ {' '.join(cmd)}  (background, log: {lf})")
    # Started from a Zed task: run it under a supervisor that stops it when Zed exits.
    zed_pid = supervise.find_zed_pid()
    if zed_pid is not None:
        say(f"debugserver will stop when Zed (pid {zed_pid}) exits")
        cmd = [sys.executable, str(Path(supervise.__file__)), str(zed_pid), *cmd]
    kw: dict = {}
    if ws.IS_WINDOWS:
        # CREATE_NO_WINDOW, not DETACHED_PROCESS: a detached process has no console,
        # so the console-mode OpenOCD/pyOCD/JLink it spawns would get a new, visible
        # console window. With CREATE_NO_WINDOW the child gets a hidden console of its
        # own that its children inherit, and it still outlives the task terminal.
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kw["start_new_session"] = True
    with open(lf, "w", encoding="utf-8") as out:
        p = subprocess.Popen(cmd, cwd=str(ctx.app), stdout=out, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, env=venv_env(), **kw)
    _pidfile(ctx).write_text(str(p.pid), encoding="utf-8")

    deadline = time.time() + timeout
    while time.time() < deadline:
        if p.poll() is not None:
            tail = lf.read_text(encoding="utf-8", errors="replace").splitlines()[-25:]
            _pidfile(ctx).unlink(missing_ok=True)
            raise ActionError("debugserver exited early:\n" + "\n".join(tail))
        if _port_open(port):
            say(f"debugserver ready on localhost:{port}")
            return port
        time.sleep(0.3)
    stop_debugserver(ctx, log)
    raise ActionError(f"debugserver did not open port {port} within {timeout:.0f}s; see {lf}")


def stage_elf(ctx: Context) -> Path:
    """Copy the app ELF to a fixed path under .zed/ so debug.json can reference it."""
    info = ws.load_build_info(ctx.build_dir)
    if info.elf is None or not info.elf.is_file():
        raise ActionError(f"ELF not found: {info.elf}")
    dst = ctx.state_dir / "zephyr.elf"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(info.elf, dst)
    write_gdbinit(ctx, info)
    return dst


def gdbinit_path(root: Path) -> Path:
    return root / ".zed" / "west-zed" / "gdbinit"


def write_gdbinit(ctx: Context, info: Optional[ws.BuildInfo] = None) -> Path:
    info = info or ws.load_build_info(ctx.build_dir)
    p = gdbinit_path(ctx.root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(ws.gdbinit_text(info), encoding="utf-8")
    return p


def _gdb_batch(ctx: Context, port: int, cmds: List[str], timeout: float, what: str,
               log: Optional[Log] = None, runner: Optional[str] = None) -> None:
    """Run `cmds` in a batch GDB session connected to the debugserver on `port`
    (after the runner's `set` options)."""
    info = ws.load_build_info(ctx.build_dir)
    gdb = info.gdb if info.gdb is not None and info.gdb.is_file() else ws.gdb_py_for(info.gdb)
    if gdb is None:
        raise ActionError("no GDB found in runners.yaml / CMakeCache.txt")
    env = venv_env()
    env.update(ws.gdb_env(gdb) if "-gdb-py" in gdb.name else {})
    cmds = [*ws.gdb_set_commands(info, runner), f"target remote localhost:{port}", *cmds]
    argv = [str(gdb), "-batch", "-nx"]
    for c in cmds:
        argv += ["-ex", c]
    argv.append(str(info.elf))
    (log or _print)(f"{what} via GDB: {'; '.join(cmds)}")
    try:
        out = subprocess.run(argv, cwd=str(ctx.app), env=env, capture_output=True, text=True,
                             errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ActionError(f"GDB did not finish ({what}) within {timeout:.0f}s") from None
    if out.returncode != 0:
        tail = (out.stdout + out.stderr).strip().splitlines()[-15:]
        raise ActionError(f"GDB failed ({what}):\n" + "\n".join(tail))


def prime_target(ctx: Context, port: int, run_to_main: bool, runner: Optional[str] = None,
                 timeout: float = 60.0, log: Optional[Log] = None) -> None:
    """Run the runner's GDB init sequence in a short batch GDB session.

    A fresh debugserver may leave the chip halted in ROM (OpenOCD on ESP32
    does), where software breakpoints in flash can't be inserted. With
    run_to_main the runner's own init (e.g. `mon reset halt`, `thb main`) runs
    and continues, then GDB disconnects leaving the target halted at main.
    Otherwise GDB detaches, so the target runs until Zed's GDB attaches.
    """
    info = ws.load_build_info(ctx.build_dir)
    cmds = [*ws.prime_commands(info, run_to_main, runner), "disconnect" if run_to_main else "detach"]
    try:
        _gdb_batch(ctx, port, cmds, timeout, "priming target", log, runner)
    except ActionError as e:
        if run_to_main and "did not finish" in str(e):
            raise ActionError(f"{e} (did the app reach main?)") from None
        raise
    (log or _print)("target ready" + (" (halted at main)" if run_to_main else ""))


def prepare_debug(ctx: Context, runner: Optional[str] = None, do_build: bool = True, do_flash: bool = True,
                  run_to_main: Optional[bool] = None, log: Optional[Log] = None) -> None:
    """(Build, flash,) stage the ELF, start a fresh background debugserver and
    prime the target (halt at main after a flash; otherwise leave it running)."""
    if do_build:
        build(ctx, log=log)
    if do_flash:
        flash(ctx, rebuild=False, log=log)
    stage_elf(ctx)
    port = start_debugserver(ctx, runner=runner, log=log)
    try:
        prime_target(ctx, port, run_to_main=do_flash if run_to_main is None else run_to_main,
                     runner=runner, log=log)
    except ActionError:
        stop_debugserver(ctx, log)
        raise


# --------------------------------------------------------------------------
# Serial monitor


def stop_monitor(ctx: Context, log: Optional[Log] = None) -> bool:
    return mon.stop_monitor(ctx.state_dir, _kill_tree, log)


def ensure_pyserial(log: Optional[Log] = None) -> None:
    if mon.import_serial() is not None:
        return
    (log or _print)("pyserial not found; installing it into the workspace venv")
    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "pip", "install", "--python", sys.executable, "pyserial"]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "pyserial"]
    run(cmd, cwd=Path.cwd(), log=log)
    import importlib
    importlib.invalidate_caches()
    if mon.import_serial() is None:
        raise ActionError("installed pyserial but could not import it")


def _halt_at_reset(ctx: Context, info: ws.BuildInfo, log: Optional[Log]) -> Optional[int]:
    """Start a debugserver and leave the target halted right after reset.

    Returns the GDB port, or None if the board can't be halted (no debug runner,
    no probe, ...); the monitor then just attaches to the running board.
    """
    say = log or _print
    if not info.debug_runner or info.gdb is None:
        return None
    try:
        port = start_debugserver(ctx, log=log)
        cmds = [*ws.reset_halt_commands(info), "disconnect"]
        _gdb_batch(ctx, port, cmds, 30.0, "halting at reset", log)
        return port
    except ActionError as e:
        stop_debugserver(ctx, log)
        say(f"west-zed: warning: could not halt the board at reset, so early output may be missed: {e}")
        return None


def _resume(ctx: Context, port: int, log: Optional[Log]) -> None:
    try:
        info = ws.load_build_info(ctx.build_dir)
        _gdb_batch(ctx, port, ws.resume_commands(info), 30.0, "resuming", log)
    finally:
        # Frees the probe; the board keeps running.
        stop_debugserver(ctx, log)


def run_monitor(ctx: Context, port: Optional[str] = None, baud: Optional[int] = None,
                from_reset: bool = False, log: Optional[Log] = None) -> None:
    """Open the board's serial console in this terminal until the user quits.

    from_reset: halt the board right after reset first, open the port, then let it
    run, so no output is lost (needs a debug probe; otherwise attaches as is).
    """
    ensure_pyserial(log)
    info = ws.load_build_info(ctx.build_dir)
    port = port or west_config_get(ctx.topdir, "zed.port")
    try:
        device = mon.find_port(info, port)
    except mon.MonitorError as e:
        raise ActionError(str(e)) from None
    baud = baud or int(west_config_get(ctx.topdir, "zed.baud") or 0) or ws.console_baud(info)
    stop_monitor(ctx, log)

    gdb_port = _halt_at_reset(ctx, info, log) if from_reset else None
    m = mon.Monitor(device, baud, esp32=info.is_esp32)
    try:
        m.open()
    except mon.MonitorError as e:
        if gdb_port is not None:
            _resume(ctx, gdb_port, log)
        raise ActionError(str(e)) from None
    pf = mon.pidfile(ctx.state_dir)
    pf.parent.mkdir(parents=True, exist_ok=True)
    pf.write_text(str(os.getpid()), encoding="utf-8")
    try:
        if gdb_port is not None:
            m.discard_input()  # output of the run started by the flash tool
            _resume(ctx, gdb_port, log)
        m.run()
    finally:
        m.close()
        try:
            if pf.read_text().strip() == str(os.getpid()):
                pf.unlink()
        except OSError:
            pass
