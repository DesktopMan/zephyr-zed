"""Drive a Zed window on Windows: launch, keystrokes, screenshots and OCR.

Zed draws its UI with GPUI and exposes nothing but the title bar to Windows UI
Automation. So pywinauto handles the window (find, focus, keyboard input,
screenshots), and the Windows built-in OCR engine (Windows.Media.Ocr) reads
the text on screen.

Keystrokes go to the foreground window: don't use the mouse or keyboard while
the tests run.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, TypeVar

from PIL import Image
from pywinauto import Desktop, keyboard

T = TypeVar("T")

# Characters with a special meaning in pywinauto's send_keys syntax.
_SEND_KEYS_SPECIAL = set("{}[]()+^%~")

# Upscaling screenshots helps OCR with Zed's small UI fonts.
_OCR_SCALE = 2


@dataclass
class OcrLine:
    text: str
    x: int
    y: int
    width: int
    height: int


def _ocr(img: Image.Image) -> List[OcrLine]:
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    img = img.convert("RGBA").resize((img.width * _OCR_SCALE, img.height * _OCR_SCALE), Image.LANCZOS)
    w = DataWriter()
    w.write_bytes(img.tobytes())
    bmp = SoftwareBitmap.create_copy_from_buffer(
        w.detach_buffer(), BitmapPixelFormat.RGBA8, img.width, img.height, BitmapAlphaMode.PREMULTIPLIED)
    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise RuntimeError("Windows OCR is not available for the user's languages")

    async def run():
        return await engine.recognize_async(bmp)

    out = []
    for line in asyncio.run(run()).lines:
        rects = [wd.bounding_rect for wd in line.words]
        x0 = min(r.x for r in rects)
        y0 = min(r.y for r in rects)
        x1 = max(r.x + r.width for r in rects)
        y1 = max(r.y + r.height for r in rects)
        s = _OCR_SCALE
        out.append(OcrLine(line.text, int(x0 / s), int(y0 / s), int((x1 - x0) / s), int((y1 - y0) / s)))
    return out


def wait_until(pred: Callable[[], Optional[T]], timeout: float, what: str, interval: float = 0.5) -> T:
    deadline = time.monotonic() + timeout
    while True:
        result = pred()
        if result:
            return result
        if time.monotonic() > deadline:
            raise TimeoutError(f"timed out after {timeout:.0f}s waiting for {what}")
        time.sleep(interval)


def write_settings(data_dir: Path, extra: Optional[dict] = None) -> None:
    """User settings for a test profile (`<user-data-dir>/config/settings.json`)."""
    settings = {
        # Zed's own path prompt (typeable) instead of the native file dialog.
        "use_system_path_prompts": False,
        "auto_update": False,
        "telemetry": {"diagnostics": False, "metrics": False},
        "restore_on_startup": "none",
        # Otherwise the project opens in Restricted Mode: no language servers,
        # no project settings, and a trust dialog that steals the keyboard.
        "session": {"trust_all_worktrees": True},
        # Keep the run offline and quiet: no default html extension, no AI.
        "auto_install_extensions": {"html": False},
        "disable_ai": True,
    }
    settings.update(extra or {})
    cfg = data_dir / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "settings.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")


class Zed:
    """A Zed process with an isolated `--user-data-dir`."""

    def __init__(self, exe: Path, data_dir: Path, artifacts: Path) -> None:
        self.exe = exe
        self.data_dir = data_dir
        self.artifacts = artifacts
        self.proc: Optional[subprocess.Popen] = None
        self.window = None
        self._shots = 0

    # -- lifecycle ------------------------------------------------------
    def launch(self, *paths: Path, timeout: float = 60) -> "Zed":
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen([str(self.exe), "--user-data-dir", str(self.data_dir), *map(str, paths)])

        def find():
            for w in Desktop(backend="uia").windows(class_name="Zed::Window"):
                try:
                    if w.process_id() == self.proc.pid:
                        return w
                except Exception:  # noqa: BLE001 - window may vanish while enumerating
                    pass
            return None

        self.window = wait_until(find, timeout, "the Zed window")
        # Let the workspace finish its first layout before sending keys.
        wait_until(lambda: any(self.screen_text_lines()), timeout, "Zed to draw its UI")
        time.sleep(1)
        return self

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            subprocess.call(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.proc.wait(timeout=15)
        self.proc = None

    # -- input ----------------------------------------------------------
    def focus(self) -> None:
        self.window.set_focus()

    def keys(self, keys: str, pause: float = 0.3) -> None:
        """pywinauto key syntax, e.g. "^+p" (Ctrl+Shift+P), "{ENTER}", "{ESC}"."""
        self.focus()
        keyboard.send_keys(keys)
        time.sleep(pause)

    def type(self, text: str, pause: float = 0.3) -> None:
        self.focus()
        escaped = "".join("{%s}" % c if c in _SEND_KEYS_SPECIAL else c for c in text)
        keyboard.send_keys(escaped, with_spaces=True, pause=0.01)
        time.sleep(pause)

    def command(self, name: str) -> None:
        """Run a command palette action by name, e.g. "zed: install dev extension"."""
        self.keys("{ESC}")
        self.keys("^+p", pause=0.8)
        self.type(name, pause=1.0)
        self.wait_for_text(re.escape(name), timeout=10)
        self.keys("{ENTER}", pause=1.0)

    # -- output ---------------------------------------------------------
    def screenshot(self, name: Optional[str] = None) -> Image.Image:
        img = self.window.capture_as_image()
        self._shots += 1
        img.save(self.artifacts / f"{self._shots:02d}-{name or 'shot'}.png")
        return img

    def screen_text_lines(self) -> List[OcrLine]:
        return _ocr(self.window.capture_as_image())

    def screen_text(self) -> str:
        return "\n".join(line.text for line in self.screen_text_lines())

    def wait_for_screen(self, check: Callable[[List[OcrLine]], Optional[T]], timeout: float, what: str) -> T:
        """Wait until `check(ocr_lines)` returns something truthy."""
        last: List[str] = []

        def poll():
            lines = self.screen_text_lines()
            last[:] = [ln.text for ln in lines]
            return check(lines)

        try:
            return wait_until(poll, timeout, what, interval=1.0)
        except TimeoutError as e:
            self.screenshot("timeout")
            raise TimeoutError(f"{e}; screen had:\n  " + "\n  ".join(last)) from None

    def wait_for_text(self, pattern: str, timeout: float = 30) -> OcrLine:
        """Wait until an OCR'd line matches `pattern` (regex, case-insensitive).

        OCR sometimes inserts spaces ("app\\prj . conf"), so each line is also
        matched with its spaces removed.
        """
        rx = re.compile(pattern, re.IGNORECASE)

        def match(ln: OcrLine) -> bool:
            return bool(rx.search(ln.text) or rx.search(ln.text.replace(" ", "")))

        return self.wait_for_screen(lambda lines: next((ln for ln in lines if match(ln)), None),
                                    timeout, f"text /{pattern}/ on screen")

    def colorful_pixels(self, box) -> int:
        """Number of saturated (syntax-highlighted) pixels in a window-relative box.

        The default editor text color is a light gray; highlighted tokens
        (keywords, strings, ...) are colored.
        """
        img = self.window.capture_as_image().convert("RGB").crop(box)
        px = img.tobytes()
        return sum(1 for i in range(0, len(px), 3) if max(px[i:i + 3]) - min(px[i:i + 3]) > 60)

    def open_file(self, name: str, timeout: float = 20) -> None:
        """Open a project file through the file finder (Ctrl+P)."""
        self.keys("{ESC}")
        self.keys("^p", pause=0.8)
        self.type(name, pause=0.5)
        rx = re.compile(re.escape(name), re.IGNORECASE)

        # The query line itself matches too, and "Create File: <name>" shows
        # up when nothing matched yet: wait for a real result row.
        def has_result(lines):
            hits = [ln for ln in lines if rx.search(ln.text) and "create file" not in ln.text.lower()]
            return len(hits) >= 2

        self.wait_for_screen(has_result, timeout, f"file finder result for {name}")
        self.keys("{ENTER}", pause=1.0)

    def log(self) -> str:
        p = self.data_dir / "logs" / "Zed.log"
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
