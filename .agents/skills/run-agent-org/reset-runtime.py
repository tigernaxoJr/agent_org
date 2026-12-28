"""Create, switch, or permanently delete an Agent Org runtime."""

import argparse
import sqlite3
from functools import partial
from pathlib import Path

from yaml import YAMLError

from agent_org.config import load_config
from agent_org.runtime_admin import (
    RuntimeAction,
    RuntimeOperation,
    RuntimeRefused,
    failure_text,
    prepare_runtime,
    review_setting,
)
from agent_org.ui.auth import load_dotenv

REPO = Path(__file__).resolve().parents[3]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "runtime", type=Path, help="Runtime path relative to the config file"
    )
    parser.add_argument("--config", type=Path, default=REPO / "runner" / "config.yaml")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--switch", action="store_true", help="Use an existing runtime"
    )
    actions.add_argument(
        "--delete", action="store_true", help="Permanently delete the specified runtime"
    )
    args = parser.parse_args()
    load_dotenv(REPO / ".env")  # ORG_DATA_DIR says where the service keeps its settings.

    try:
        config = args.config.resolve(strict=True)
        settings = load_config(config)
        previous = settings.runtime_root
        action: RuntimeAction = (
            "delete" if args.delete else "switch" if args.switch else "create"
        )
        operation = RuntimeOperation(REPO, config, previous, action, args.runtime)
        target = operation.target()
        # Refuse a broken runtime before switching to it. A new one keeps the review setting.
        review = review_setting(settings) if action == "create" else None
        prepare = None if args.delete else partial(prepare_runtime, review=review)
        current = operation.apply(prepare=prepare)
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error, YAMLError) as error:
        detail = "" if isinstance(error, RuntimeRefused) else f"{type(error).__name__}: {error}\n"
        parser.exit(1, f"{failure_text(error)}\n{detail}")
    if args.delete:
        print(f"Deleted runtime: {target}")
    else:
        print(f"Previous runtime: {previous}")
        print(f"Current runtime: {current}")


if __name__ == "__main__":
    main()
