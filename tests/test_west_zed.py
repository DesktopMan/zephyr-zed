import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from west_zed import actions, generate, launch, project, supervise  # noqa: E402
from west_zed import workspace as ws  # noqa: E402
from west_zed.__main__ import main  # noqa: E402

RUNNERS_YAML = """\
# Available runners configured by board.cmake.
runners:
- openocd
- esp32

flash-runner: esp32
debug-runner: openocd

config:
  board_dir: /ws/zephyr/boards/x
  elf_file: zephyr.elf
  gdb: {gdb}

args:
  openocd:
    - --no-load
    - --gdb-init
    - mon reset halt
  esp32:
    - --esp-flash-size=4MB
"""


@pytest.fixture
def workspace(tmp_path):
    top = tmp_path / "ws"
    (top / ".west").mkdir(parents=True)
    (top / ".west" / "config").write_text("[manifest]\npath = manifest\n\n[zephyr]\nbase = external/zephyr\n")
    app = top / "samples" / "blinky"
    (app / "src").mkdir(parents=True)
    (app / "CMakeLists.txt").write_text("project(x)\n")
    (app / "prj.conf").write_text("CONFIG_GPIO=y\n")
    (app / "src" / "main.c").write_text("int main(void){return 0;}\n")

    sdk_bin = tmp_path / "sdk" / "gnu" / "xtensa-esp32s3" / "bin"
    sdk_bin.mkdir(parents=True)
    gdb = sdk_bin / "xtensa-gdb.exe"
    gdb.write_bytes(b"MZ")
    (sdk_bin / "xtensa-gdb-py.exe").write_bytes(b"MZ ... python312.dll ...")

    build = app / "build"
    (build / "zephyr").mkdir(parents=True)
    (build / "CMakeCache.txt").write_text(
        "BOARD:STRING=adafruit_feather_esp32s3_tft/esp32s3/procpu\n"
        f"CMAKE_C_COMPILER:FILEPATH={ws.to_posix(sdk_bin / 'xtensa-gcc.exe')}\n"
        f"ZEPHYR_SDK_INSTALL_DIR:PATH={ws.to_posix(tmp_path / 'sdk')}\n"
    )
    (build / "zephyr" / "runners.yaml").write_text(RUNNERS_YAML.format(gdb=ws.to_posix(gdb)))
    (build / "zephyr" / "zephyr.elf").write_bytes(b"\x7fELF")
    return top, app


def test_discovery(workspace):
    top, app = workspace
    assert ws.find_topdir(app / "src") == top
    assert ws.find_app_dir(app / "src" / "main.c", top) == app
    assert ws.find_app_dir(top, top) is None
    assert ws.zephyr_base(top) == top / "external/zephyr"


def test_build_info(workspace):
    _, app = workspace
    info = ws.load_build_info(app / "build")
    assert info.configured
    assert info.is_esp32
    assert info.debug_runner == "openocd"
    assert info.gdb_port() == 3333
    assert info.gdb_port("jlink") == 2331
    assert info.elf == app / "build" / "zephyr" / "zephyr.elf"
    assert ws.gdb_py_for(info.gdb).name == "xtensa-gdb-py.exe"
    assert ws.gdb_python_dll(ws.gdb_py_for(info.gdb)) == "python312.dll"


def test_mini_yaml_matches_pyyaml():
    text = RUNNERS_YAML.format(gdb="/x/gdb")
    mini = ws._mini_yaml(text)
    assert mini["runners"] == ["openocd", "esp32"]
    assert mini["debug-runner"] == "openocd"
    assert mini["args"]["openocd"] == ["--no-load", "--gdb-init", "mon reset halt"]
    assert mini["config"]["gdb"] == "/x/gdb"


def test_resolve_context_uses_file_then_state(workspace):
    top, app = workspace
    ctx = actions.resolve_context(root=str(top), file=str(app / "src" / "main.c"))
    assert ctx.app == app and ctx.build_dir == app / "build"
    # No file: falls back to the remembered app.
    ctx2 = actions.resolve_context(root=str(top), file=".")
    assert ctx2.app == app


def test_resolve_context_outside_workspace(tmp_path):
    with pytest.raises(actions.ActionError):
        actions.resolve_context(root=str(tmp_path), file=".")


def test_strip_jsonc():
    text = '{\n // c\n "a": "http://x", /* b */ "b": [1,2,],\n}'
    assert json.loads(generate.strip_jsonc(text)) == {"a": "http://x", "b": [1, 2]}


def test_generate_merges_user_entries(workspace):
    top, app = workspace
    zed = top / ".zed"
    zed.mkdir()
    (zed / "tasks.json").write_text('[ // mine\n {"label": "my task", "command": "echo"},\n {"label": "west: build", "command": "old"}\n]')
    (zed / "debug.json").write_text('[{"label": "my debug", "adapter": "CodeLLDB"}]')
    (zed / "settings.json").write_text('{"tab_size": 2, "lsp": {"clangd": {"binary": {"arguments": ["--query-driver=old", "--log=verbose"]}}}}')

    ctx = actions.resolve_context(root=str(top), file=str(app / "prj.conf"))
    generate.generate(ctx)

    tasks = json.loads((zed / "tasks.json").read_text())
    labels = [t["label"] for t in tasks]
    assert labels == ["my task", "west: build", "west: build (pristine)", "west: run"]  # old ones dropped
    build = next(t for t in tasks if t["label"] == "west: build")
    assert build["command"] != "old" and "${ZED_FILE:.}" in build["args"]

    debug = json.loads((zed / "debug.json").read_text())
    assert [d["label"] for d in debug] == ["my debug", "Zephyr: debug (adafruit_feather_esp32s3_tft/esp32s3/procpu)"]
    ours = debug[1]
    assert ours["adapter"] == "GDB" and ours["request"] == "attach"
    assert ours["target"] == "localhost:3333"
    assert ours["gdb_path"].endswith("xtensa-gdb-py.exe")
    # Build step is inline, so it doesn't show up in the task picker.
    assert ours["build"]["args"][2] == "prepare-debug" and "${ZED_FILE:.}" in ours["build"]["args"]
    assert ours["build"]["label"] not in labels

    settings = json.loads((zed / "settings.json").read_text())
    assert settings["tab_size"] == 2
    args = settings["lsp"]["clangd"]["binary"]["arguments"]
    assert args[0].startswith("--query-driver=") and args[0].endswith("/bin/*")
    assert "--query-driver=old" not in args and "--log=verbose" in args
    assert settings["auto_install_extensions"]["devicetree"] is True

    clangd = (app / ".clangd").read_text()
    assert clangd.startswith(generate.CLANGD_MARKER)
    assert "CompilationDatabase: build" in clangd

    # Idempotent.
    generate.generate(ctx)
    assert json.loads((zed / "tasks.json").read_text()) == tasks


def test_unmanaged_clangd_left_alone(workspace):
    top, app = workspace
    (app / ".clangd").write_text("CompileFlags:\n  Add: [-DMINE]\n")
    ctx = actions.resolve_context(root=str(top), app=str(app))
    warnings = generate.generate(ctx)
    assert (app / ".clangd").read_text() == "CompileFlags:\n  Add: [-DMINE]\n"
    assert any(".clangd" in w for w in warnings)
    generate.generate(ctx, force=True)
    assert (app / ".clangd").read_text().startswith(generate.CLANGD_MARKER)


def test_stage_elf(workspace):
    top, app = workspace
    ctx = actions.resolve_context(root=str(top), app=str(app))
    dst = actions.stage_elf(ctx)
    assert dst == top / ".zed" / "west-zed" / "zephyr.elf"
    assert dst.read_bytes() == b"\x7fELF"


def test_query_driver_prefers_whole_sdk(workspace, tmp_path):
    _, app = workspace
    info = ws.load_build_info(app / "build")
    # Stays valid when a board change switches to another SDK toolchain.
    assert generate.query_driver(info) == ws.to_posix(tmp_path / "sdk") + "/**/bin/*"
    info.sdk_dir = None
    assert generate.query_driver(info).endswith("xtensa-esp32s3/bin/*")


def test_write_json_skips_identical_content(tmp_path):
    p = tmp_path / "x.json"
    generate.write_json(p, {"a": 1})
    p.touch()
    mtime = p.stat().st_mtime_ns
    os.utime(p, ns=(mtime - 10**9, mtime - 10**9))
    generate.write_json(p, {"a": 1})
    assert p.stat().st_mtime_ns == mtime - 10**9
    generate.write_json(p, {"a": 2})
    assert json.loads(p.read_text()) == {"a": 2}


def test_init_without_app_writes_common_files(workspace):
    top, _ = workspace
    # At the topdir with Zephyr as the manifest repo there's no app to pick.
    (top / ".west" / "config").write_text("[manifest]\npath = zephyr\n\n[zephyr]\nbase = zephyr\n")
    (top / "zephyr").mkdir()
    with pytest.raises(actions.NoAppError):
        actions.resolve_context(root=str(top))
    assert main(["init", "--root", str(top)]) == 0
    tasks = json.loads((top / ".zed" / "tasks.json").read_text())
    assert "west: build" in [t["label"] for t in tasks]
    settings = json.loads((top / ".zed" / "settings.json").read_text())
    assert settings["auto_install_extensions"]["ini"] is True
    assert settings["file_types"]["ini"] == ["*_defconfig"]
    assert not (top / ".zed" / "debug.json").exists()


def test_app_found_in_manifest_repo_at_topdir(workspace):
    top, app = workspace
    # T3 workspace: the manifest repo (here `samples`) holds the app.
    (top / ".west" / "config").write_text("[manifest]\npath = samples\n\n[zephyr]\nbase = zephyr\n")
    ctx = actions.resolve_context(root=str(top))
    assert ctx.app == app


def test_refresh_reports_changed_debug_config(workspace):
    top, app = workspace
    ctx = actions.resolve_context(root=str(top), app=str(app))
    assert project.refresh(ctx) is False  # first write is not a change
    assert project.refresh(ctx) is False
    # Switch to a board with another debug runner port.
    ry = app / "build" / "zephyr" / "runners.yaml"
    ry.write_text(ry.read_text().replace("debug-runner: openocd", "debug-runner: jlink"))
    assert project.refresh(ctx) is True
    assert generate.our_debug_entries(top)[0]["target"] == "localhost:2331"


def test_prepare_debug_stops_when_debug_config_changed(workspace, monkeypatch):
    top, app = workspace
    ctx = actions.resolve_context(root=str(top), app=str(app))
    generate.generate(ctx)
    ry = app / "build" / "zephyr" / "runners.yaml"
    ry.write_text(ry.read_text().replace("debug-runner: openocd", "debug-runner: jlink"))
    started = []
    monkeypatch.setattr(actions, "prepare_debug", lambda *a, **k: started.append(k))
    with pytest.raises(actions.ActionError, match="Start debugging again"):
        project.prepare_debug(ctx, do_build=False, do_flash=False)
    assert not started
    project.prepare_debug(ctx, do_build=False, do_flash=False)  # second try goes ahead
    assert started


def test_build_task_refreshes_config(workspace, monkeypatch):
    top, app = workspace
    monkeypatch.setattr(actions, "run", lambda *a, **k: 0)
    assert main(["build", "--root", str(top), "--file", str(app / "src" / "main.c")]) == 0
    assert (app / ".clangd").read_text().startswith(generate.CLANGD_MARKER)
    assert generate.our_debug_entries(top)


def test_open_inits_once_then_launches_zed(workspace, monkeypatch):
    top, app = workspace
    opened = []
    monkeypatch.setattr(launch, "open_in_zed", lambda cmd, paths: opened.append((cmd, paths)))
    monkeypatch.setenv("WEST_ZED_EXE", "/opt/zed/bin/zed")
    calls = []
    real_init = project.init
    monkeypatch.setattr(project, "init", lambda *a, **k: calls.append(1) or real_init(*a, **k))

    assert launch.needs_init(top)
    assert main(["open", str(top), "--app", str(app)]) == 0
    assert opened == [(["/opt/zed/bin/zed"], [top])]
    assert generate.our_debug_entries(top)
    assert not launch.needs_init(top)
    # Second time: files are current, nothing is regenerated.
    assert main(["open", str(top)]) == 0
    assert len(calls) == 1 and len(opened) == 2


def test_open_without_zed_fails_before_init(workspace, monkeypatch):
    top, _ = workspace
    monkeypatch.delenv("WEST_ZED_EXE", raising=False)
    monkeypatch.setattr(actions, "west_config_get", lambda *a: None)
    monkeypatch.setattr(launch.shutil, "which", lambda name: None)
    monkeypatch.setattr(launch, "zed_candidates", lambda: [])
    assert main(["open", str(top)]) == 1
    assert not (top / ".zed").exists()


def test_gdbinit_and_prime_commands(workspace):
    _, app = workspace
    info = ws.load_build_info(app / "build")
    # Zed's DAP session only gets the `set` options; no hooks.
    assert "define" not in ws.gdbinit_text(info)
    # Fixture runner args: --gdb-init "mon reset halt" (no thb) -> no continue.
    assert ws.prime_commands(info, run_to_main=True) == ["mon reset halt"]
    assert ws.prime_commands(info, run_to_main=False) == []
    info.runner_args["openocd"] = [
        "--gdb-init", "set remote hardware-watchpoint-limit 2",
        "--gdb-init", "maintenance flush register-cache",
        "--gdb-init", "mon esp appimage_offset 0x0",
        "--gdb-init", "mon reset halt",
        "--gdb-init", "thb main",
    ]
    assert ws.gdb_set_commands(info) == ["set remote hardware-watchpoint-limit 2"]
    assert ws.prime_commands(info, run_to_main=True) == [
        "maintenance flush register-cache", "mon esp appimage_offset 0x0", "mon reset halt", "thb main", "continue"]
    assert ws.prime_commands(info, run_to_main=False) == [
        "maintenance flush register-cache", "mon esp appimage_offset 0x0"]


def test_find_zed_pid_walks_ancestors():
    # python (40) -> pwsh (30) -> zed (20) -> explorer (10)
    table = {40: (30, "python.exe"), 30: (20, "pwsh.exe"), 20: (10, "Zed.exe"), 10: (1, "explorer.exe")}
    assert supervise.find_zed_pid(40, table.get) == 20
    assert supervise.find_zed_pid(40, {**table, 20: (10, "code.exe")}.get) is None
    assert supervise.find_zed_pid(40, {40: (30, "python"), 30: (40, "sh")}.get) is None  # cycle
    assert supervise.find_zed_pid(40, {40: (30, "python"), 30: (20, "zed-editor")}.get) == 30


def test_find_zed_pid_real_process_table():
    # Not running under Zed here; must not crash and must not find one.
    if os.environ.get("ZED_TERM"):
        pytest.skip("running inside a Zed terminal")
    assert supervise.find_zed_pid() is None


def test_supervise_kills_command_tree_when_zed_exits(tmp_path):
    import subprocess
    import time

    fake_zed = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    marker = tmp_path / "grandchild.pid"
    # The supervised command starts a grandchild (like west -> openocd) and waits on it.
    cmd = [sys.executable, "-c",
           "import subprocess, sys, pathlib;"
           "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
           f"pathlib.Path({str(marker)!r}).write_text(str(g.pid)); g.wait()"]
    kw = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
          if supervise.IS_WINDOWS else {"start_new_session": True})
    sup = subprocess.Popen([sys.executable, supervise.__file__, str(fake_zed.pid), *cmd], **kw)
    try:
        deadline = time.time() + 20
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.1)
        grandchild = supervise._Watch(int(marker.read_text()))
        assert grandchild.alive() and sup.poll() is None

        fake_zed.kill()
        fake_zed.wait()
        sup.wait(timeout=15)
        deadline = time.time() + 10
        while grandchild.alive() and time.time() < deadline:
            time.sleep(0.1)
        assert not grandchild.alive()
    finally:
        fake_zed.kill()
        if sup.poll() is None:
            sup.kill()


@pytest.mark.parametrize("flash_runner, expected", [("esp32", ["build", "flash"]), (None, ["build", "build -t run"])])
def test_run_flashes_or_runs(workspace, monkeypatch, flash_runner, expected):
    top, app = workspace
    calls = []
    monkeypatch.setattr(actions, "build", lambda ctx, target=None, **k: calls.append("build" + (f" -t {target}" if target else "")))
    monkeypatch.setattr(actions, "flash", lambda ctx, **k: calls.append("flash"))
    real = ws.load_build_info
    monkeypatch.setattr(ws, "load_build_info", lambda d: (lambda i: (setattr(i, "flash_runner", flash_runner), i)[1])(real(d)))
    actions.run_app(actions.resolve_context(root=str(top), file=str(app / "prj.conf")))
    assert calls == expected


def test_debugserver_state_survives_pristine_and_build_stops_it(workspace, monkeypatch):
    top, app = workspace
    ctx = actions.resolve_context(root=str(top), file=str(app / "prj.conf"))
    assert ctx.build_dir not in actions._pidfile(ctx).parents  # pristine can't delete it
    killed, ran = [], []
    monkeypatch.setattr(actions, "_kill_tree", killed.append)
    monkeypatch.setattr(actions, "run", lambda cmd, **k: ran.append(cmd))

    actions._pidfile(ctx).parent.mkdir(parents=True, exist_ok=True)
    actions._pidfile(ctx).write_text("111")
    legacy = actions._legacy_pidfile(ctx)
    legacy.parent.mkdir(parents=True)
    legacy.write_text("222")
    actions.build(ctx, pristine=True)
    assert killed == [111, 222] and len(ran) == 1
    assert not actions._pidfile(ctx).exists() and not legacy.exists()

    actions._pidfile(ctx).write_text("333")
    actions.build(ctx, cmake_only=True)  # configure-only (init) leaves a running server alone
    assert killed == [111, 222]
    actions.build(ctx)
    assert killed == [111, 222, 333]


# --------------------------------------------------------------------------
# Serial monitor

from types import SimpleNamespace  # noqa: E402

from west_zed import monitor as mon  # noqa: E402


def _port(device, vid=None, pid=0, desc="x"):
    return SimpleNamespace(device=device, vid=vid, pid=pid, description=desc)


def test_pick_port():
    bt = _port("COM3")  # Bluetooth serial ports have no USB VID
    esp, cp210x, other = _port("COM6", 0x303A), _port("COM7", 0x10C4), _port("COM9", 0x1234)
    assert mon.pick_port([bt, esp]) == "COM6"
    assert mon.pick_port([esp, other]) == "COM6"  # only one known probe/bridge
    assert mon.pick_port([esp, cp210x], is_esp32=True) == "COM6"
    with pytest.raises(mon.MonitorError, match="zed.port"):
        mon.pick_port([esp, cp210x])
    with pytest.raises(mon.MonitorError, match="no USB serial port"):
        mon.pick_port([bt])


def test_console_baud(workspace):
    _, app = workspace
    info = ws.load_build_info(app / "build")
    assert ws.console_baud(info) == 115200  # no zephyr.dts
    # zephyr.dts lists a node's properties before its child nodes.
    (app / "build" / "zephyr" / "zephyr.dts").write_text("""/ {
	chosen {
		zephyr,console = &uart1;
	};
	soc {
		uart0: serial@1000 {
			current-speed = < 9600 >;
		};
		usart1: uart1: serial@2000 {
			compatible = "x";
			current-speed = < 0x70800 >;
			child {
				current-speed = < 1 >;
			};
		};
		usb_serial: usb_serial@3000 {
			status = "okay";
			child {
				current-speed = < 1 >;
			};
		};
	};
};
""")
    assert ws.console_baud(info) == 0x70800  # uart1's own, not uart0's or the child's
    dts = app / "build" / "zephyr" / "zephyr.dts"
    dts.write_text(dts.read_text().replace("&uart1", "&usb_serial"))
    assert ws.console_baud(info) == 115200  # USB console without a speed


def test_reset_halt_and_resume_commands(workspace):
    _, app = workspace
    info = ws.load_build_info(app / "build")
    info.runner_args["openocd"] = [
        "--gdb-init", "set remote hardware-watchpoint-limit 2",
        "--gdb-init", "mon esp appimage_offset 0x20000",
        "--gdb-init", "mon reset halt",
        "--gdb-init", "thb main",
    ]
    assert ws.reset_halt_commands(info) == ["mon esp appimage_offset 0x20000", "mon reset halt"]
    # detach alone leaves an OpenOCD target halted
    assert ws.resume_commands(info) == ["monitor resume", "detach"]
    info.runner_args["openocd"] = []
    assert ws.reset_halt_commands(info) == ["monitor reset halt"]
    info.debug_runner = "jlink"
    assert ws.reset_halt_commands(info) == ["monitor reset"]
    assert ws.resume_commands(info) == ["monitor go", "detach"]


def test_flash_stops_monitor_but_not_unrelated_pids(workspace, monkeypatch):
    top, app = workspace
    ctx = actions.resolve_context(root=str(top), file=str(app / "prj.conf"))
    killed = []
    monkeypatch.setattr(actions, "_kill_tree", killed.append)
    monkeypatch.setattr(actions, "run", lambda *a, **k: 0)
    monkeypatch.setattr(mon.time, "sleep", lambda s: None)
    pf = mon.pidfile(ctx.state_dir)
    pf.parent.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(mon, "_is_python", lambda pid: pid == 4242)
    pf.write_text("4242")
    actions.flash(ctx)
    assert killed == [4242] and not pf.exists()

    pf.write_text("999")  # stale: the PID now belongs to something else
    actions.flash(ctx)
    assert killed == [4242] and not pf.exists()


@pytest.mark.parametrize("args, flash_runner, monitored", [
    ([], "esp32", True), (["--no-monitor"], "esp32", False), ([], None, False)])
def test_run_task_opens_monitor_after_flash(workspace, monkeypatch, args, flash_runner, monitored):
    top, app = workspace
    calls = []
    monkeypatch.setattr(actions, "run_app", lambda ctx, **k: calls.append("run"))
    monkeypatch.setattr(actions, "run_monitor", lambda ctx, **k: calls.append(("monitor", k)))
    real = ws.load_build_info
    monkeypatch.setattr(ws, "load_build_info", lambda d: (lambda i: (setattr(i, "flash_runner", flash_runner), i)[1])(real(d)))
    assert main(["run", "--root", str(top), "--file", str(app / "prj.conf"), *args]) == 0
    assert calls[0] == "run"
    if monitored:
        assert calls[1] == ("monitor", {"port": None, "baud": None, "from_reset": True})
    else:
        assert calls == ["run"]
