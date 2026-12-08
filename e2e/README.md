# End-to-end tests in Zed

These tests open a project set up by `west zed init` in a real Zed and use it through
the UI, the way a user would. Windows only.

```
uv venv .tmp/e2e-venv --python 3.12
uv pip install --python .tmp/e2e-venv/Scripts/python.exe -r e2e/requirements.txt
.tmp/e2e-venv/Scripts/python.exe -m pytest e2e
```

**Don't touch the mouse or keyboard while they run.** Keystrokes go to whichever window
has focus. A run takes about 30 s. The first run takes longer because it downloads
Zed.

## What happens

1. `setup_zed.py` downloads Zed (pinned version and SHA-256) to `.tmp/e2e/downloads/`,
   then unpacks it into `.tmp/e2e/zed-<version>/`. Zed for Windows only ships as an
   Inno Setup installer, so it is unpacked with
   [innounp](https://github.com/jrathlev/InnoUnpacker-Windows-GUI) (also pinned), the
   tool Scoop uses for Zed. The installer is never run, so nothing gets registered on
   the system. Run `python e2e/setup_zed.py` on its own to just fetch Zed.
2. The tests create a fake west workspace in the system temp folder: a Zephyr app
   plus a `.venv` whose `west` is the stub in `fake_west/`. The stub logs every call
   to `west-calls.jsonl` and fakes the CMake outputs, so no Zephyr or SDK is needed.
   (It can't go under `.tmp/`: Zed applies the repo's `.gitignore` to it and hides
   every file.) Then it runs west-zed's `init` there, as a user would run
   `west zed init` before opening the folder. The stub west has no extension
   commands, so it calls `python -m west_zed init` directly. It turns off every
   entry in the generated `auto_install_extensions`, so the run doesn't download
   extensions.
3. Zed starts with an isolated `--user-data-dir` (`.tmp/e2e/run/zed-data`), so your
   own Zed settings and extensions are never touched. The settings trust the
   project, turn off AI and auto-update, and use Zed's own path prompt instead of the
   native file dialog.
4. `test_in_zed.py`, in order:
   - Checks that `init` ran `west build --cmake-only` and wrote
     `.zed/tasks.json`, `debug.json`, `settings.json` and `app/.clangd`.
   - Runs `west: build` from `task: spawn`. Checks that west was called and that
     Zed's terminal shows the task finished successfully.
   - Opens `debugger: start` and checks that both "Zephyr: ..." scenarios are
     listed.

## How the UI is driven

Zed draws everything on the GPU and exposes only its title bar to Windows UI
Automation. So `zedui.py` combines:
- **pywinauto** to find and focus the window, send keystrokes and take screenshots
- **Windows' built-in OCR** (`Windows.Media.Ocr` via the `winrt` packages) to read
  text off the screen

Assertions use OCR'd text, files on disk and Zed's log. OCR quirks to keep in mind:
- It can't read upper-case names with underscores such as `CONFIG_GPIO`.
- It sometimes reads `o` as `0` or `l` as `1`.
- It inserts spaces into paths. `wait_for_text` also matches with spaces removed.

So match on surrounding text where you can.

Screenshots of every step, and of each failure, are saved to
`.tmp/e2e/run/screenshots/`, along with `Zed.log`.

`ZED_E2E_EXE=<path to Zed.exe>` uses an existing Zed instead of the pinned download.
To update the pin, change `ZED_VERSION` and `ZED_SHA256` in `setup_zed.py`.
