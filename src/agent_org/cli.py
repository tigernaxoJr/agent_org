"""The org command line entry point."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from agent_org.validation import validate_files


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="org")
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser(
        "validate", help="validate roles, registry and task cards"
    )
    validate.add_argument(
        "--root", type=Path, default=Path.cwd(), help="org repo directory"
    )
    validate.add_argument("cards", type=Path, nargs="*", help="task card JSON files")
    args = parser.parse_args(argv)
    errors = validate_files(args.root, args.cards)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("Validation passed.")
    return 0
