"""Run one part of the stack: container-stack <part> [arguments]."""

import importlib
import pkgutil
import sys

import container_stack


def parts() -> list[str]:
    """The modules that can be run, by the names used on the command line."""
    names = (module.name for module in pkgutil.iter_modules(container_stack.__path__))
    return sorted(name.replace("_", "-") for name in names if name != "cli")


def main(argv: list[str] | None = None) -> int:
    """Run the named part's main() with the remaining arguments."""
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] not in parts():
        names = "|".join(parts()) or "part"
        print(f"usage: container-stack <{names}> [arguments]", file=sys.stderr)
        return 2
    module = importlib.import_module(f"container_stack.{args[0].replace('-', '_')}")
    return int(module.main(args[1:]) or 0)
