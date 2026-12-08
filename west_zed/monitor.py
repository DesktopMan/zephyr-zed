"""Serial monitor for the board's console, run in the task's terminal.

Uses pyserial (installed into the venv on first use if missing). Output goes
to the terminal as raw bytes, so Zephyr's log colors and shell escape sequences
work. Keys typed in the terminal go to the board (Zephyr shell). Ctrl+C or
Ctrl+] quits.

The port is reopened if it disappears (board reset, USB re-enumeration). Only one
process can hold a COM port on Windows, and some flash runners use the same
port, so every flash first stops a running monitor (see `stop_monitor`), the
same way it stops a leftover debugserver.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional

from . import supervise
from . import workspace as ws

Log = Callable[[str], None]

# USB vendor IDs of the probes and USB-UART bridges boards use for their console,
# for picking a port when there is more than one.
KNOWN_VIDS = {
    0x303A: "Espressif",
    0x1366: "SEGGER J-Link",
    0x0483: "STMicroelectronics",
    0x0D28: "DAPLink",
    0x1915: "Nordic",
    0x2FE3: "Zephyr USB",
    0x2E8A: "Raspberry Pi",
    0x239A: "Adafruit",
    0x1FC9: "NXP",
    0x10C4: "Silicon Labs CP210x",
    0x1A86: "WCH CH34x",
    0x0403: "FTDI",
}

QUIT_KEYS = ("\x03", "\x1d")  # Ctrl+C, Ctrl+]


class MonitorError(RuntimeError):
    pass


def import_serial():
    try:
        import serial  # noqa: F401
        import serial.tools.list_ports  # noqa: F401
    except ImportError:
        return None
    return serial


# --------------------------------------------------------------------------
# Picking the port


def _describe(p) -> str:
    vid = f" [{p.vid:04x}:{p.pid:04x}]" if p.vid is not None else ""
    return f"{p.device} ({p.description}){vid}"


def pick_port(ports: List, is_esp32: bool = False) -> str:
    """The console port among `ports` (pyserial ListPortInfo-like objects)."""
    usb = [p for p in ports if getattr(p, "vid", None) is not None]
    if len(usb) == 1:
        return usb[0].device
    known = [p for p in usb if p.vid in KNOWN_VIDS]
    if is_esp32:
        esp = [p for p in known if p.vid == 0x303A]
        if len(esp) == 1:
            return esp[0].device
    if len(known) == 1:
        return known[0].device
    if not usb:
        raise MonitorError("no USB serial port found; is the board connected? "
                           "(or set one: west config zed.port <PORT>)")
    listing = "\n".join("  " + _describe(p) for p in (known or usb))
    raise MonitorError(f"more than one serial port; pick one with `west config zed.port <PORT>`:\n{listing}")


def find_port(info: ws.BuildInfo, configured: Optional[str] = None) -> str:
    if configured:
        return configured
    serial = import_serial()
    if serial is None:
        raise MonitorError("pyserial is not installed")
    return pick_port(list(serial.tools.list_ports.comports()), info.is_esp32)


# --------------------------------------------------------------------------
# Who holds the port


def pidfile(state_dir: Path) -> Path:
    return state_dir / "monitor.pid"


def _is_python(pid: int) -> bool:
    """Guard against a stale pid file naming a reused PID."""
    if supervise.IS_WINDOWS:
        entry = supervise._process_table_windows().get(pid)
    else:
        entry = supervise._parent_and_name_posix(pid)
    return entry is not None and "python" in entry[1].lower()


def stop_monitor(state_dir: Path, kill: Callable[[int], None], log: Optional[Log] = None) -> bool:
    """Stop a monitor started by an earlier run, so the port is free for flashing."""
    pf = pidfile(state_dir)
    if not pf.is_file():
        return False
    try:
        pid = int(pf.read_text().strip())
    except ValueError:
        pid = 0
    stopped = False
    if pid and pid != os.getpid() and _is_python(pid):
        (log or print)(f"stopping serial monitor (pid {pid}) to free the port")
        kill(pid)
        stopped = True
        time.sleep(0.3)  # let the OS release the port
    pf.unlink(missing_ok=True)
    return stopped


# --------------------------------------------------------------------------
# Terminal


class _Keys:
    """Raw-ish keyboard input from the terminal, as bytes for the board."""

    # msvcrt prefixes these keys with '\x00' or '\xe0'.
    _WIN_SPECIAL = {"H": b"\x1b[A", "P": b"\x1b[B", "M": b"\x1b[C", "K": b"\x1b[D",
                    "G": b"\x1b[H", "O": b"\x1b[F", "S": b"\x1b[3~"}

    def __init__(self):
        self._old = None
        self.enabled = sys.stdin is not None and sys.stdin.isatty()
        if self.enabled and not supervise.IS_WINDOWS:
            import termios
            fd = sys.stdin.fileno()
            self._old = termios.tcgetattr(fd)
            new = termios.tcgetattr(fd)
            new[0] &= ~(termios.ICRNL | termios.IXON)  # Enter sends '\r'
            new[3] &= ~(termios.ICANON | termios.ECHO)  # keep ISIG: Ctrl+C quits
            new[6][termios.VMIN] = 1
            new[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, new)

    def restore(self) -> None:
        if self._old is not None:
            import termios
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSAFLUSH, self._old)
            self._old = None

    def read(self) -> Optional[bytes]:
        """Next key(s); None to quit."""
        if supervise.IS_WINDOWS:
            import msvcrt
            ch = msvcrt.getwch()
            if ch in QUIT_KEYS:
                return None
            if ch in ("\x00", "\xe0"):
                return self._WIN_SPECIAL.get(msvcrt.getwch(), b"")
            return ch.encode("utf-8")
        data = os.read(sys.stdin.fileno(), 64)
        if not data or any(k.encode() in data for k in QUIT_KEYS):
            return None
        return data


def _enable_vt_output() -> None:
    """Let the Windows console interpret ANSI colors/cursor moves from the board."""
    if not supervise.IS_WINDOWS:
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if k32.GetConsoleMode(h, ctypes.byref(mode)):
            k32.SetConsoleMode(h, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:  # noqa: BLE001 - cosmetic
        pass


def _note(msg: str) -> None:
    sys.stdout.write(f"\r\n--- {msg} ---\r\n")
    sys.stdout.flush()


# --------------------------------------------------------------------------
# The monitor


class Monitor:
    def __init__(self, port: str, baud: int, esp32: bool = False):
        self.port = port
        self.baud = baud
        self.esp32 = esp32
        self.ser = None
        self._stop = threading.Event()

    def open(self, timeout: float = 10.0) -> None:
        """Open the port, retrying while it (re)appears."""
        serial = import_serial()
        deadline = time.time() + timeout
        while True:
            s = serial.Serial()
            s.port, s.baudrate, s.timeout = self.port, self.baud, 0.1
            if self.esp32:
                # DTR/RTS drive reset and boot mode on ESP32 boards (USB-Serial-JTAG
                # and the auto-reset circuit on USB-UART boards); asserting them on
                # open would reset the chip or put it in download mode.
                s.dtr = False
                s.rts = False
            try:
                s.open()
                self.ser = s
                return
            except (serial.SerialException, OSError) as e:
                if time.time() >= deadline:
                    raise MonitorError(f"could not open {self.port}: {e}") from None
                time.sleep(0.3)

    def discard_input(self) -> None:
        if self.ser is not None:
            self.ser.reset_input_buffer()

    def close(self) -> None:
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:  # noqa: BLE001
                pass
            self.ser = None

    def _reader(self) -> None:
        serial = import_serial()
        out = sys.stdout.buffer
        while not self._stop.is_set():
            try:
                data = self.ser.read(self.ser.in_waiting or 1) if self.ser else b""
            except (serial.SerialException, OSError, TypeError, AttributeError):
                self.close()
                _note(f"{self.port} disconnected; waiting for it to come back")
                while not self._stop.is_set():
                    try:
                        self.open(timeout=0)
                        _note(f"reconnected to {self.port}")
                        break
                    except MonitorError:
                        time.sleep(0.5)
                continue
            if data:
                out.write(data)
                out.flush()

    def run(self) -> None:
        """Copy port -> terminal and keys -> port until Ctrl+C / Ctrl+]."""
        _enable_vt_output()
        keys = _Keys()
        hint = "Ctrl+C to quit" if keys.enabled else "stop the task to quit"
        _note(f"serial monitor on {self.port} at {self.baud} baud; {hint}")
        reader = threading.Thread(target=self._reader, daemon=True)
        reader.start()
        try:
            if not keys.enabled:
                while reader.is_alive():
                    reader.join(0.5)
                return
            while True:
                data = keys.read()
                if data is None:
                    break
                if data and self.ser is not None:
                    try:
                        self.ser.write(data)
                    except Exception:  # noqa: BLE001 - reader handles reconnects
                        pass
        except KeyboardInterrupt:
            pass
        finally:
            keys.restore()
            self._stop.set()
            reader.join(1.0)
            self.close()
            _note("monitor closed")
