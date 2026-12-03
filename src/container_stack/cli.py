"""Run one part of the stack: container-stack <part> [arguments]."""

import importlib
import pkgutil
import sys
from pathlib import Path

import container_stack


def runnable(name: str) -> bool:
    source = Path(container_stack.__path__[0], f"{name}.py")
    return source.is_file() and "\ndef main(" in source.read_text()


def parts() -> list[str]:
    """The modules that define main, by the names used on the command line, unimported."""
    names = (module.name for module in pkgutil.iter_modules(container_stack.__path__))
    return sorted(name.replace("_", "-") for name in names if name != "cli" and runnable(name))


def main(argv: list[str] | None = None) -> int:
    """Run the named part's main() with the remaining arguments."""
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] in parts():
        module = importlib.import_module(f"container_stack.{args[0].replace('-', '_')}")
        if hasattr(module, "main"):
            return int(module.main(args[1:]) or 0)
    names = "|".join(parts()) or "part"
    print(f"usage: container-stack <{names}> [arguments]", file=sys.stderr)
    return 2
