import sys
import types

import pytest

from container_stack import cli


def test_no_part_prints_the_usage_and_fails(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([]) == 2
    assert capsys.readouterr().err.startswith("usage: container-stack <")


def test_an_unknown_part_is_refused_without_importing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "parts", lambda: ["demo"])
    assert cli.main(["os"]) == 2
    assert "container_stack.os" not in sys.modules


def test_a_part_gets_the_remaining_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def run(argv: list[str]) -> int:
        seen.append(argv)
        return 3

    demo = types.ModuleType("container_stack.demo_part")
    demo.main = run  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "container_stack.demo_part", demo)
    monkeypatch.setattr(cli, "parts", lambda: ["demo-part"])
    assert cli.main(["demo-part", "--flag", "x"]) == 3
    assert seen == [["--flag", "x"]]


def test_the_cli_itself_is_not_a_part() -> None:
    assert "cli" not in cli.parts()


def test_only_modules_with_main_are_parts() -> None:
    assert "proxy-rules" not in cli.parts()
    assert "models" in cli.parts()


def test_parts_imports_no_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "container_stack.index_proxy", raising=False)
    cli.parts()
    assert "container_stack.index_proxy" not in sys.modules


def test_a_part_without_main_prints_the_usage(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "container_stack.demo_part", types.ModuleType("demo"))
    monkeypatch.setattr(cli, "parts", lambda: ["demo-part"])
    assert cli.main(["demo-part"]) == 2
    assert capsys.readouterr().err.startswith("usage: container-stack <")
