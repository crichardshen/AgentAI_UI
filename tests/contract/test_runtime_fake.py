"""Runtime × Fake CLI 契约测试（M1 4.13 / M1-05）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from agent_desk.runtime.acp_runtime import AcpRuntime

FAKE = Path(__file__).resolve().parents[1] / "fake_gemini" / "fake_acp.py"


class Sink:
    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.results: list[tuple[str, dict | None]] = []
        self.exits: list[int | None] = []

    async def on_update(self, update: dict) -> None:
        self.updates.append(update)

    async def on_permission(self, request: dict) -> dict:
        return {"outcome": {"outcome": "cancelled"}}

    async def on_prompt_result(self, turn_id: str, result: dict | None) -> None:
        self.results.append((turn_id, result))

    async def on_exit(self, exit_code: int | None, stderr_tail: str) -> None:
        self.exits.append(exit_code)


def _cli(*extra: str) -> str:
    return " ".join([sys.executable, str(FAKE), *extra])


async def test_full_turn(tmp_path):
    sink = Sink()
    rt = AcpRuntime(cli_path=_cli("--scenario", "normal"), cwd=str(tmp_path), sink=sink)
    resumed = await rt.start()
    assert resumed is False
    assert rt.gemini_session_id
    result = await rt.prompt("t_1", "hello")
    assert result == {"stopReason": "end_turn"}
    kinds = [u["update"]["sessionUpdate"] for u in sink.updates]
    assert "agent_message_chunk" in kinds
    assert "tool_call" in kinds
    await rt.close()
    assert rt.alive is False


async def test_load_fallback_when_unsupported(tmp_path):
    sink = Sink()
    rt = AcpRuntime(cli_path=_cli("--no-load"), cwd=str(tmp_path), sink=sink)
    resumed = await rt.start(resume_session_id="old-session")
    # session/load 不支持 → 降级 session/new，返回 False。
    assert resumed is False
    assert rt.gemini_session_id
    await rt.close()


async def test_load_supported(tmp_path):
    sink = Sink()
    rt = AcpRuntime(cli_path=_cli(), cwd=str(tmp_path), sink=sink)
    resumed = await rt.start(resume_session_id="old-session")
    assert resumed is True
    assert rt.gemini_session_id == "old-session"
    await rt.close()


async def test_exit_mid_turn_reports_exit(tmp_path):
    sink = Sink()
    rt = AcpRuntime(cli_path=_cli("--scenario", "exit_mid_turn"), cwd=str(tmp_path), sink=sink)
    await rt.start()
    await rt.prompt("t_1", "hello")
    await asyncio_sleep(0.5)
    assert sink.exits, "应收到 on_exit 回调"
    await rt.close()


async def asyncio_sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


@pytest.mark.parametrize("scenario", ["normal", "burst", "slow"])
async def test_scenarios_emit_updates(tmp_path, scenario):
    sink = Sink()
    rt = AcpRuntime(cli_path=_cli("--scenario", scenario, "--delay-ms", "0"),
                    cwd=str(tmp_path), sink=sink)
    await rt.start()
    result = await rt.prompt("t_1", "go")
    assert result and result.get("stopReason") == "end_turn"
    assert sink.updates
    await rt.close()
