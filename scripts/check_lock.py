"""Compare the installed distributions (excluding bootstrap pip) with exact constraint files."""

import argparse
import re
from importlib.metadata import distributions
from pathlib import Path


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def locked_pins(paths: list[Path]) -> dict[str, str]:
    pins = {}
    for path in paths:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            match = re.fullmatch(r"([a-zA-Z0-9_.-]+)==([a-zA-Z0-9.+!_-]+)", line)
            if match is None:
                raise ValueError(f"{path}:{number}: expected a single exact package==version pin")
            name, version = match.groups()
            name = canonical(name)
            if name == "pip" or name in pins:
                raise ValueError(f"{path}:{number}: unexpected duplicate or bootstrap pin for {name}")
            pins[name] = version
    return pins


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("locks", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        expected = locked_pins(args.locks)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    installed = {canonical(dist.name): dist.version for dist in distributions() if canonical(dist.name) != "pip"}
    for name in sorted(expected.keys() | installed.keys()):
        if expected.get(name) != installed.get(name):
            print(f"{name}: expected {expected.get(name, 'absent')}, installed {installed.get(name, 'absent')}")
    if expected != installed:
        return 1
    print(f"Installed distributions match all {len(expected)} lock pins.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
