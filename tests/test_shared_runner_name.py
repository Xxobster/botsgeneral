"""A runner module name shared by several bots must not mark a stopped bot as running (LLM2 OPEN-085)."""

from __future__ import annotations

from botsgeneral.discover import _is_running, bot_runtime_blob

PROC = (
    "python -m llm2.live.ema_stack_runner --pack /opt/llm2-ema-sol-1h/pack\n"
    "python -m llm2.live.pivot_runner --pack /opt/llm2-autonomy-376-sol-sma540/pack"
)


def _ema(name: str) -> dict:
    return {
        "path": f"/opt/{name}",
        "process_match": [f"--pack /opt/{name}/pack", "ema_stack_runner"],
        "systemd_match": [name],
    }


def test_stopped_bot_not_running_because_another_uses_the_same_runner():
    assert not _is_running(_ema("llm2-ema-eth-1h"), [], [], PROC)
    autonomy = {"path": "/opt/llm2-autonomy-705-eth-ema1320",
                "process_match": ["llm2.live.pivot_runner", "autonomy-705"]}
    assert not _is_running(autonomy, [], [], PROC)
    assert bot_runtime_blob(_ema("llm2-ema-eth-1h"), screens=[], systemd_lines=[], proc_blob=PROC) == ""


def test_running_bot_still_found_by_own_pack_or_unit():
    assert _is_running(_ema("llm2-ema-sol-1h"), [], [], PROC)
    assert _is_running(_ema("llm2-ema-eth-1h"), [], ["llm2-ema-eth-1h.service"], PROC)


def test_entry_without_own_pack_keeps_the_runner_name():
    catch_all = {"path": "/home/llm2", "process_match": ["micro_runner"]}
    assert _is_running(catch_all, [], [], "python -m llm2.live.micro_runner")
