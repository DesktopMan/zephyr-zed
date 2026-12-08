"""Fixtures for the Zed end-to-end tests.

Everything lives under <repo>/.tmp/e2e/ (git-ignored):
  zed-<version>/   Zed unpacked by setup_zed.py (kept between runs)
  run/             this run: Zed user data dir, screenshots, Zed.log
The fake west workspace goes in the system temp folder (see west_workspace).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import setup_zed  # noqa: E402
from zedui import Zed, write_settings  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
FAKE_WEST = Path(__file__).resolve().parent / "fake_west" / "west"
RUN_DIR = setup_zed.E2E_TMP / "run"


def remove_run_dir() -> None:
    # Older runs linked a cached wasi-sdk into the data dir with a junction.
    # Unlink it first so rmtree can't delete the cache through it.
    sdk = RUN_DIR / "zed-data" / "extensions" / "build" / "wasi-sdk"
    if os.path.isjunction(sdk) or sdk.is_symlink():
        os.rmdir(sdk)
    shutil.rmtree(RUN_DIR, ignore_errors=True)


def pytest_collection_modifyitems(config, items):
    if sys.platform != "win32":
        skip = pytest.mark.skip(reason="the Zed UI tests drive a Windows desktop session")
        for item in items:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def run_dir() -> Path:
    remove_run_dir()
    RUN_DIR.mkdir(parents=True)
    return RUN_DIR


@pytest.fixture(scope="session")
def zed_exe() -> Path:
    exe = os.environ.get("ZED_E2E_EXE")
    return Path(exe) if exe else setup_zed.ensure_zed()


def make_west_workspace(top: Path) -> Path:
    """A west workspace with one Zephyr app and a .venv whose `west` is the stub."""
    (top / ".west").mkdir(parents=True)
    (top / ".west" / "config").write_text("[manifest]\npath = zephyr\n\n[zephyr]\nbase = zephyr\n",
                                          encoding="utf-8")
    (top / "zephyr").mkdir()
    app = top / "app"
    (app / "src").mkdir(parents=True)
    (app / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20.0)\nfind_package(Zephyr)\nproject(app)\n"
        "target_sources(app PRIVATE src/main.c)\n", encoding="utf-8")
    (app / "prj.conf").write_text("# e2e test app\nCONFIG_GPIO=y\nCONFIG_LOG=y\n", encoding="utf-8")
    (app / "src" / "main.c").write_text("int main(void)\n{\n\treturn 0;\n}\n", encoding="utf-8")

    venv = top / ".venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    site = venv / "Lib" / "site-packages"
    shutil.copytree(FAKE_WEST, site / "west", ignore=shutil.ignore_patterns("__pycache__"))
    py = venv / "Scripts" / "python.exe"
    subprocess.run([str(py), "-c", "import west"], check=True)
    return top


def west_zed_init(top: Path) -> None:
    """What `west zed init --app app` does. The stub west has no extension
    commands, so run the same CLI directly with the workspace venv's Python."""
    py = top / ".venv" / "Scripts" / "python.exe"
    env = dict(os.environ, PYTHONPATH=str(REPO))
    subprocess.run([str(py), "-m", "west_zed", "init", "--root", str(top), "--app", str(top / "app")],
                   cwd=str(top), env=env, check=True)
    # Keep the run offline: don't let Zed download the recommended extensions.
    settings = top / ".zed" / "settings.json"
    data = json.loads(settings.read_text(encoding="utf-8"))
    data["auto_install_extensions"] = {k: False for k in data["auto_install_extensions"]}
    settings.write_text(json.dumps(data, indent=2), encoding="utf-8")


@pytest.fixture(scope="session")
def west_workspace(run_dir) -> Path:
    # Not under .tmp/: Zed applies the repo's .gitignore (which ignores .tmp/)
    # to folders below it, hiding every file from the file finder.
    top = Path(tempfile.mkdtemp(prefix="zephyr-zed-e2e-")) / "ws"
    (run_dir / "workspace.txt").write_text(str(top), encoding="utf-8")
    make_west_workspace(top)
    west_zed_init(top)  # the user runs this before opening the folder in Zed
    yield top
    shutil.rmtree(top.parent, ignore_errors=True)


@pytest.fixture(scope="session")
def zed(zed_exe, run_dir, west_workspace):
    """One Zed window on the fake west workspace, shared by the tests in order."""
    data = run_dir / "zed-data"
    write_settings(data)
    z = Zed(zed_exe, data, artifacts=run_dir / "screenshots")
    z.launch(west_workspace)
    yield z
    z.screenshot("final")
    if (data / "logs" / "Zed.log").is_file():
        shutil.copy2(data / "logs" / "Zed.log", run_dir / "Zed.log")
    z.close()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Save a screenshot when a test fails."""
    outcome = yield
    rep = outcome.get_result()
    if rep.when == "call" and rep.failed and "zed" in item.funcargs:
        try:
            item.funcargs["zed"].screenshot(f"FAILED-{item.name}")
        except Exception:  # noqa: BLE001 - best effort
            pass
