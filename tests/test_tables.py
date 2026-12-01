import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
JOBS: dict[str, Any] = tomllib.loads((ROOT / "jobs.toml").read_text())
MODELS: dict[str, Any] = tomllib.loads((ROOT / "models.toml").read_text())
BARE = {"--init", "--read-only", "--no-healthcheck"}
VALUED = {
    "--pull", "--log-driver", "--user", "--cap-drop", "--security-opt", "--pids-limit",
    "--ulimit", "--memory", "--memory-swap", "--cpus", "--network", "--ip", "--tmpfs",
    "--mount", "--workdir", "--env",
}  # fmt: skip
ONCE = VALUED - {"--tmpfs", "--mount", "--env"}


def options(args: list[str]) -> list[tuple[str, str]]:
    """Pair each docker run option with its value; an option outside the two sets fails."""
    pairs, rest = [], list(args)
    while rest:
        name = rest.pop(0)
        assert name in BARE | VALUED, f"{name} is not an option a job may have"
        pairs.append((name, "" if name in BARE else rest.pop(0)))
    return pairs


def kinds() -> dict[str, list[tuple[str, str]]]:
    return {name: options(kind["args"]) for name, kind in JOBS["kinds"].items() if "args" in kind}


def values(pairs: list[tuple[str, str]], name: str) -> list[str]:
    return [value for option, value in pairs if option == name]


def test_both_tables_are_protected() -> None:
    settings = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["task-agent"]
    assert {"jobs.toml", "models.toml"} <= set(settings["protected"])


def test_every_kind_with_arguments_has_every_wall() -> None:
    for name, pairs in kinds().items():
        for option in BARE:
            assert values(pairs, option) == [""], f"{name}: {option}"
        for option in ONCE:
            assert len(values(pairs, option)) == 1, f"{name}: {option}"
        assert values(pairs, "--cap-drop") == ["ALL"], name
        assert values(pairs, "--security-opt") == ["no-new-privileges"], name
        assert values(pairs, "--user") == ["1000:1000"], name
        assert values(pairs, "--pull") == ["never"], name
        assert values(pairs, "--memory") == values(pairs, "--memory-swap"), name
        assert values(pairs, "--network") == ["{network}"], name
        assert values(pairs, "--ip") == ["{address}"], name


def test_the_only_mounts_are_the_worktree_and_its_git_file_read_only() -> None:
    for name, pairs in kinds().items():
        assert values(pairs, "--mount") == [
            "type=bind,source={worktree},target={worktree}",
            "type=bind,source={worktree}/.git,target={worktree}/.git,readonly",
        ], name
        assert values(pairs, "--workdir") == ["{worktree}"], name
        assert [value.split(":")[0] for value in values(pairs, "--tmpfs")] == [
            "/tmp",
            "/home/agent",
        ]


def test_prepare_has_the_walls_of_a_session() -> None:
    session, prepare = (
        [pair for pair in pairs if pair[0] != "--env"]
        for pairs in (kinds()["session"], kinds()["prepare"])
    )
    assert session == prepare


def test_no_job_is_given_a_credential_or_a_way_past_its_proxy() -> None:
    for pairs in kinds().values():
        for value in values(pairs, "--env"):
            key, _, held = value.partition("=")
            assert not any(word in key for word in ("KEY", "SECRET", "PASSWORD")), value
            assert "TOKEN" not in key or held == "none", value
    assert "HTTPS_PROXY=http://index-proxy:3128" in values(kinds()["prepare"], "--env")
    assert "ANTHROPIC_BASE_URL=http://model-proxy:8080" in values(kinds()["session"], "--env")


def test_a_kind_without_arguments_copies_the_session() -> None:
    for name, kind in JOBS["kinds"].items():
        if "args" not in kind:
            assert kind["like"] == "session" and kind["command"], name


def test_each_kind_is_on_a_network_of_its_slot_and_only_a_session_is_announced() -> None:
    assert set(JOBS["peers"]) == {"session", "index"}
    for name, kind in JOBS["kinds"].items():
        if "args" in kind:
            assert kind["net"] in JOBS["peers"], name
            assert kind["announce"] is (kind["net"] == "session"), name
            assert kind["worktree"] is True and kind["seconds"] > 0, name


def test_slots_share_no_network_and_no_address() -> None:
    nets = [slot[net] for slot in JOBS["slots"] for net in JOBS["peers"]]
    assert len(JOBS["slots"]) == 2
    assert len({net["network"] for net in nets}) == len(nets)
    assert len({net["address"] for net in nets}) == len(nets)
    assert all(set(slot) == set(JOBS["peers"]) for slot in JOBS["slots"])


def test_one_model_is_switched_on_and_its_rules_are_the_narrow_ones() -> None:
    (row,) = [row for row in MODELS["models"] if row["enabled"]]
    assert row["paths"] and set(row["unpriced"]) <= set(row["paths"])
    assert row["tool_types"] == ["custom"]
    assert not {"url", "file"} & set(row["source_types"])
    risky = {"mcp_servers", "container", "speed", "inference_geo", "service_tier", "fallbacks"}
    assert "model" in row["body_keys"] and not risky & set(row["body_keys"])
    assert len(row["prices"]) == 5 and all(price > 0 for price in row["prices"].values())


def test_caps_and_limits_are_positive_and_ordered() -> None:
    caps, limits = MODELS["caps"], MODELS["limits"]
    assert 0 < caps["session"] <= caps["day"] <= caps["month"]
    assert set(limits) == {"max_tokens", "body_bytes", "inflight"}
    assert all(isinstance(value, int) and value > 0 for value in limits.values())
