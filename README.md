# Zephyr / west for Zed

Zephyr RTOS development in the [Zed](https://zed.dev) editor: west build / flash / debug
tasks, GDB debugging on real hardware, and clangd set up for the Zephyr cross toolchain.
Works on Windows, macOS and Linux.

This repo is a west extension (`west zed`). [`e2e/`](e2e/) has end-to-end tests that
drive a real Zed (Windows).

## Install

West only loads extension commands from projects in the workspace manifest. A `pip
install` won't add `west zed`.

**Plain Zephyr workspace** (`west init -m https://github.com/zephyrproject-rtos/zephyr`):
Zephyr's `west.yml` imports `zephyr/submanifests/`. Add a file there. Zephyr's
`.gitignore` ignores it, so the Zephyr checkout stays clean.

```yaml
# zephyr/submanifests/zed.yaml
manifest:
  projects:
    - name: zephyr-zed
      url: https://github.com/DesktopMan/zephyr-zed
      revision: main
      west-commands: west-commands.yml
```

**Your own manifest repo:** add the same project entry to its `west.yml`.

Then:

```
west update zephyr-zed
west zed open            # from the workspace topdir or your app's folder
```

Use `west zed open` every time you open the project.

## Commands

```
west zed open          [FOLDER] [--app DIR] [-d BUILD] [--init] [--zed PATH]
west zed init          [--root DIR] [--file F | --app DIR] [-d BUILD] [--force] [--no-configure]
west zed build         [...] [-p] [-t TARGET] [--cmake-only]
west zed flash         [...] [-r RUNNER] [--rebuild]
west zed run           [...] [--no-monitor] [--port PORT] [--baud N]
west zed monitor       [...] [--port PORT] [--baud N] [--reset]
west zed debugserver   [...] [-r RUNNER] [--foreground | --stop]
west zed prepare-debug [...] [--no-build] [--no-flash]
```

`open` and `init` are for you. The others are what the Zed tasks call, as
`python -m west_zed ...` with the workspace venv's Python. `debugserver --foreground`,
`debugserver --stop`, `monitor` and `prepare-debug --no-build --no-flash` (start a
server to attach to a running target) have no task; run them yourself if you need them.

- **`open`** runs `init` if the `.zed/` files are missing or out of date (for example
  after you move the workspace or recreate its venv), then opens the folder in Zed. To
  find Zed it tries, in order: `--zed`, `$WEST_ZED_EXE`, `west config zed.path`, `zed`
  or `zeditor` on PATH, the usual install locations (Windows installer,
  `/Applications/Zed.app`, `~/.local/bin/zed`), then the `dev.zed.Zed` Flatpak.
- **`init`** writes the files without opening Zed. Run it from the folder you'll open in
  Zed, or pass `--root`.

**How the app is chosen:** `--app`, else the nearest folder at or above `--file` that has
`CMakeLists.txt` and `prj.conf`, else the last app used from this root, else the only
app below the root. At the workspace topdir, it searches the manifest repo instead,
unless that repo is Zephyr itself. The build dir defaults to `<app>/build`. If no app
can be chosen, `init` writes only `tasks.json` and `settings.json`, and the first
`west: build` adds the rest.

## How it works

Zed extensions can't run code when a project opens, can't add tasks to C files, and have
no UI APIs. So the setup lives in a west extension command that you run yourself.
`west zed open` (or `west zed init`):

1. Runs CMake (`west build --cmake-only`) if `<app>/build` has no `runners.yaml`, so
   `compile_commands.json` and the runner config exist.
2. For ESP32 boards, installs Espressif's OpenOCD (`openocd-esp32` from PyPI) into the
   venv if it's missing. The OpenOCD in the Zephyr SDK can't debug ESP32.
3. Writes these project files. Entries you added yourself are kept.
   - `.zed/tasks.json`: `west: build`, `west: build (pristine)` and `west: run`
     (build, flash, then the serial console in the task terminal; see below. On
     `native_sim`/`qemu_*` boards, which have no flash runner, it runs the app instead). Kept to the everyday ones on purpose: for anything
     else (menuconfig, other runners, ...) use `west` directly. All of them act on the
     app of the active file.
   - `.zed/debug.json`: `Zephyr: debug`, using Zed's built-in GDB adapter (GDB's DAP
     mode).
   - `.zed/settings.json`: clangd `--query-driver` for the Zephyr SDK, plus
     auto-install of the `devicetree`, `kconfig`, `ini` and `neocmake` extensions.
     `ini` highlights `prj.conf` and other `.conf` files; `*_defconfig` files are
     mapped to it too. One catch: Zed's toggle-comment may insert `; ` there, and
     Kconfig only accepts `#` comments.
   - `<app>/.clangd`: points clangd at `build/compile_commands.json` and removes GCC-only
     flags that clang rejects.
4. Opens the folder in Zed (`open` only).

**The files stay current.** Every build, flash and debug task rewrites these files for
the app it built. So working on another app only means running `west: build` once in it.
After a board change, `debug.json` gets the new GDB and port. Zed has already read the
debug scenario by the time its build step runs, though. So when the configuration
changes, the build step stops with "Start debugging again", and the second try uses the
new configuration.

**How debugging starts.** Before debugging, Zed runs the scenario's build step
(`west zed prepare-debug`; it's defined inline in `debug.json`, so it isn't in the task
picker). It:
1. Runs `west build`, then `west flash`.
2. Copies the ELF to `.zed/west-zed/zephyr.elf`.
3. Starts a fresh `west debugserver` in the background and waits for its GDB port.
4. Prepares the chip with a short batch GDB session that runs the runner's `--gdb-init`
   commands from `runners.yaml` (e.g. `mon reset halt`, `thb main`), continues, and
   disconnects. This leaves the chip halted at `main`.

Zed's GDB then attaches with `target localhost:<port>`.

Step 4 exists because a fresh OpenOCD halts ESP32 chips in ROM, where breakpoints in
flash can't be set, and Zed's GDB attach can't run to `main` by itself.

**The serial console.** After flashing, `west: run` opens the board's console in its
terminal without missing any output, including the boot banner:
1. Starts the debugserver and runs the runner's reset commands (`mon reset halt`), so
   the chip is halted before it runs any code.
2. Opens the serial port and discards what the run started by the flash tool printed.
3. Resumes the chip and stops the debugserver, so the probe is free again.

Without a debug probe (no debug runner, or the halt fails), it prints a warning and
attaches to the running board instead. Keys you type go to the board (Zephyr shell),
and Ctrl+C or Ctrl+] quits. If the port disappears (USB re-enumeration), the monitor
waits for it and reconnects.

The port is `--port`, else `west config zed.port`, else the only USB serial port, else
the only one from a known debug probe or USB-UART bridge vendor. The baud rate is
`--baud`, else `west config zed.baud`, else the console's `current-speed` in the built
devicetree, else 115200. On ESP32 boards DTR and RTS stay low when the port opens, since they drive reset and boot mode. The monitor needs
pyserial; it is installed into the venv if missing.

Only one process can hold a serial port on Windows, and some flash runners flash
through the console port. So every flash (`west: run`, `west: flash`, starting a debug
session) first stops a monitor left running by an earlier `west: run`. Its PID file is
`.zed/west-zed/monitor.pid`. `west zed monitor` opens the console without flashing;
add `--reset` to halt and reset the board first, as `run` does.

**When the debugserver stops.** Zed has no hook for "debug session ended", so the
background `west debugserver` stays up after you stop debugging. It is stopped:
- when Zed exits. A small supervisor process watches the Zed process that ran the
  task and stops the server with everything it started. Closing just a project window doesn't count, since all Zed windows share one process.
- before every build, flash or debug start. Servers never pile up, a leftover server
  can't block the probe, and it never keeps running against a stale build.
- by hand: `west zed debugserver --stop`.

Its PID file and log (`debugserver.log`) are in `.zed/west-zed/`, not the build dir, so
a pristine build doesn't lose track of a running server.

Started outside Zed (e.g. `west zed debugserver` in a terminal), there is no Zed to
watch, so the server runs until stopped by one of the other two ways.

## Requirements

- A west workspace with this repo in its manifest (see Install). The tasks run
  with the same Python that runs `west zed`, normally the workspace venv. If you move
  the workspace or recreate the venv, `west zed open` notices and regenerates the
  tasks.
- **Zephyr SDK 1.0 or newer**, for debugging. Zed's GDB adapter needs GDB 14+ built
  with Python (`<target>-gdb-py`); SDK 0.16/0.17 ship GDB 12. On Windows, `gdb-py`
  needs the matching `pythonXY.dll` (SDK 1.0.x: Python 3.12). The generator finds it
  in the venv's base Python and sets `PYTHONHOME`/`PATH` for GDB in `debug.json`.
- Board selection works as usual for west: `west config build.board ...`, the
  `BOARD` environment variable, or the existing build's CMake cache.

## Status

Tested on Windows 11 with Zephyr 4.4, SDK 1.0.1 and an Adafruit Feather ESP32-S3 TFT
(OpenOCD over USB-JTAG). These all worked:
- CMake bootstrap of an unconfigured app
- task generation
- build + flash + background debugserver
- GDB DAP attach with breakpoints and Zephyr thread awareness

These were all driven by scripts acting the way Zed does. A full run inside Zed itself
is still pending.

`west zed open`/`init` have unit tests and were run with real west 1.x on Windows. The
macOS and Linux paths for finding Zed are untested.

## Development

The package uses only the standard library, plus PyYAML if it's installed (west depends
on it).

```
python -m pytest           # unit tests (tests/)
python -m pytest e2e       # drives a real Zed; see e2e/README.md
```

## License

Apache-2.0, the same as Zephyr. See [LICENSE](LICENSE).
