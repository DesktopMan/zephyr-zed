import json
import os
import sys
from pathlib import Path

BOARD = "qemu_cortex_m3"
RUNNERS_YAML = """\
runners:
- openocd
- qemu
flash-runner: openocd
debug-runner: openocd
config:
  board_dir: {topdir}/zephyr/boards/qemu/cortex_m3
  elf_file: zephyr.elf
args:
  openocd:
  - --gdb-init
  - mon reset halt
  qemu: []
"""


def topdir() -> Path:
    for d in [Path.cwd(), *Path.cwd().parents]:
        if (d / ".west" / "config").is_file():
            return d
    raise SystemExit("fake west: not inside a west workspace")


def opt(args, *names):
    for i, a in enumerate(args):
        if a in names and i + 1 < len(args):
            return args[i + 1]
    return None


def build(args, top: Path) -> None:
    build_dir = Path(opt(args, "-d", "--build-dir") or "build").resolve()
    (build_dir / "zephyr").mkdir(parents=True, exist_ok=True)
    (build_dir / "CMakeCache.txt").write_text(f"BOARD:STRING={BOARD}\n", encoding="utf-8")
    (build_dir / "zephyr" / "runners.yaml").write_text(
        RUNNERS_YAML.format(topdir=top.as_posix()), encoding="utf-8")
    (build_dir / "compile_commands.json").write_text("[]\n", encoding="utf-8")
    if "--cmake-only" not in args:
        (build_dir / "zephyr" / "zephyr.elf").write_bytes(b"\x7fELF fake")
    print(f"fake west: build ok ({build_dir})", flush=True)


def main(argv) -> int:
    top = topdir()
    with open(top / "west-calls.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": argv, "cwd": os.getcwd()}) + "\n")
    cmd, args = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "build":
        build(args, top)
    elif cmd == "config":
        return 1  # no config values set
    elif cmd in ("flash", "debugserver"):
        print(f"fake west: {cmd} ok", flush=True)
    else:
        print(f"fake west: unsupported command {argv}", file=sys.stderr)
        return 2
    return 0


sys.exit(main(sys.argv[1:]))
