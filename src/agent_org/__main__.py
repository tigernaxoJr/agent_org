import sys


def main() -> int:
    if sys.argv[1:2] == ["start"] and "--dev" in sys.argv[2:]:
        # Skip the full command line: see agent_org.dev for why it stays this small.
        from agent_org.dev import supervise

        return supervise(sys.argv[2:])
    from agent_org.cli import main as cli

    return cli()


if __name__ == "__main__":
    raise SystemExit(main())
