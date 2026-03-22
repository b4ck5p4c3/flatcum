"""Colored terminal output helpers."""

import sys

RESET = "\033[0m"
RED = "\033[31m"
YELLOW = "\033[33m"
DIM = "\033[2m"

_verbose = False


def set_verbose(v: bool) -> None:
    global _verbose
    _verbose = v


def info(msg: str) -> None:
    print(msg, file=sys.stderr)


def verbose(msg: str) -> None:
    if _verbose:
        print(f"  {DIM}{msg}{RESET}", file=sys.stderr)


def error(msg: str) -> None:
    print(f"{RED}❌ Error: {msg}{RESET}", file=sys.stderr)
    sys.exit(1)


def warn(msg: str) -> None:
    print(f"{YELLOW}⚠️  {msg}{RESET}", file=sys.stderr)
