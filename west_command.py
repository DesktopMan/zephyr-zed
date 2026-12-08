"""`west zed ...` extension command.

This is the entry point for users: add this repository to the west manifest
(see the README), then run `west zed open`. It exposes the same CLI as
`python -m west_zed`, which is what the generated Zed tasks call.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from west.commands import WestCommand  # noqa: E402

from west_zed.__main__ import main  # noqa: E402


class Zed(WestCommand):
    def __init__(self):
        super().__init__(
            "zed",
            "Zephyr integration for the Zed editor",
            "Set up a Zed project for a Zephyr app and open it:\n"
            "  west zed open [FOLDER] [--app DIR]\n"
            "Run `west zed -h` for all subcommands.",
            accepts_unknown_args=True,
        )

    def do_add_parser(self, parser_adder):
        return parser_adder.add_parser(self.name, help=self.help, description=self.description, add_help=False)

    def do_run(self, args, unknown):
        raise SystemExit(main(unknown))
