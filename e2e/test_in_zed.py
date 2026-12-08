"""End-to-end: open a project set up by `west zed init` in a real Zed and use it through the UI.

The tests share one Zed window and run in file order: each step builds on the
previous one, like a user working through the setup.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zedui import Zed, wait_until


def west_calls(ws: Path) -> list:
    p = ws / "west-calls.jsonl"
    if not p.is_file():
        return []
    return [json.loads(line)["argv"] for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def read_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


def test_west_zed_init_generated_project_config(west_workspace: Path):
    ws = west_workspace
    app = ws / "app"
    # `west zed init` ran before Zed started (see conftest.west_workspace).
    # With no runners.yaml yet, it ran CMake (`west build --cmake-only`), then
    # wrote the .zed/ files.
    cmake_runs = [c for c in west_calls(ws) if c[:1] == ["build"] and "--cmake-only" in c]
    assert cmake_runs, f"expected a `west build --cmake-only` call, got {west_calls(ws)}"
    assert (app / "build" / "zephyr" / "runners.yaml").is_file()

    labels = {t["label"] for t in read_json(ws / ".zed" / "tasks.json")}
    assert labels == {"west: build", "west: build (pristine)", "west: run"}, labels
    debug_labels = {d["label"] for d in read_json(ws / ".zed" / "debug.json")}
    assert "Zephyr: debug (qemu_cortex_m3)" in debug_labels, debug_labels

    settings = read_json(ws / ".zed" / "settings.json")
    assert "devicetree" in settings["auto_install_extensions"], settings
    assert (app / ".clangd").read_text(encoding="utf-8").startswith("# managed by west-zed")


def test_build_task_runs_west_from_task_picker(zed: Zed, west_workspace: Path):
    before = len(west_calls(west_workspace))
    zed.command("task: spawn")
    zed.type("west: build", pause=1.0)
    zed.wait_for_text(r"west: build", timeout=15)
    zed.screenshot("task-picker")
    zed.keys("{ENTER}")

    def full_build():
        new = west_calls(west_workspace)[before:]
        return [c for c in new if c[:1] == ["build"] and "--cmake-only" not in c]

    calls = wait_until(full_build, 60, "the `west: build` task to call west build")
    app = west_workspace / "app"
    assert str(app / "build") in calls[0] or (app / "build").as_posix() in calls[0], calls
    # The task's output shows up in Zed's terminal panel, and Zed reports the
    # exit status. (OCR reads "ok" as "0k", so match on Zed's own line.)
    zed.wait_for_text(r"fake west: build", timeout=30)
    zed.wait_for_text(r"Task 'west: build' finished successfully", timeout=30)
    zed.screenshot("build-task-output")


def test_debug_scenarios_listed_in_debugger(zed: Zed):
    zed.command("debugger: start")
    zed.wait_for_text(r"Zephyr: debug", timeout=20)
    zed.screenshot("debug-scenarios")
    zed.keys("{ESC}")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
