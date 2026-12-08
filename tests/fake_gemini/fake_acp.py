#!/usr/bin/env python3
"""Fake Gemini CLI：最小 ACP 替身，供确定性测试（M1 4.13）。

通过 ``AGENT_DESK_CLI_PATH="python tests/fake_gemini/fake_acp.py"`` 注入。
场景（``--scenario``）：normal / slow / burst / error / exit_mid_turn / permission / never_end。
参数：``--chunk-size``、``--delay-ms``、``--total-chunks``、``--cancel-delay``、``--no-load``、
``--load-replay-text``、``--record-frames <path>``（录制全部收发的 JSON-RPC 报文）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import uuid


class FakeAcp:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self._out_lock = threading.Lock()
        self._reverse: dict = {}
        self._next_id = 1000
        self.load_enabled = not args.no_load
        self._record = (
            open(args.record_frames, "a", encoding="utf-8") if args.record_frames else None
        )

    # ---- IO ----
    def _rec(self, direction: str, line: str) -> None:
        if self._record:
            self._record.write(f"{direction} {line}\n")
            self._record.flush()

    def send(self, msg: dict) -> None:
        line = json.dumps(msg, ensure_ascii=False)
        with self._out_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        self._rec("S", line)

    def respond(self, rid, result) -> None:
        self.send({"jsonrpc": "2.0", "id": rid, "result": result})

    def error(self, rid, code: int, message: str) -> None:
        self.send({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})

    def notify(self, method: str, params: dict) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def session_update(self, session_id: str, update: dict) -> None:
        self.notify("session/update", {"sessionId": session_id, "update": update})

    def reverse_request(self, method: str, params: dict, timeout: float = 10.0):
        rid = self._next_id
        self._next_id += 1
        event = threading.Event()
        box: dict = {}
        self._reverse[rid] = (event, box)
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        event.wait(timeout)
        return box.get("result")

    # ---- 主循环 ----
    def run(self) -> None:
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            self._rec("R", raw)
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if "method" not in msg and "id" in msg:
                entry = self._reverse.pop(msg["id"], None)
                if entry:
                    entry[1]["result"] = msg.get("result")
                    entry[0].set()
                continue
            self.handle(msg)

    def handle(self, msg: dict) -> None:
        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            self.respond(rid, {
                "protocolVersion": 1,
                "agentInfo": {"name": "fake-gemini", "version": "0.72.1"},
                "authMethods": [],
            })
        elif method == "session/new":
            self.respond(rid, {
                "sessionId": "fake-" + uuid.uuid4().hex[:8],
                "modes": {"currentModeId": "plan",
                          "availableModes": [{"id": "plan"}, {"id": "default"}]},
                "models": {"currentModelId": "fake-model",
                           "availableModels": [{"modelId": "fake-model"}]},
            })
        elif method == "session/load":
            if not self.load_enabled:
                self.error(rid, -32601, "Method not found")
            else:
                if self.args.load_replay_text:
                    self.session_update(params.get("sessionId"), {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": self.args.load_replay_text},
                    })
                self.respond(rid, {"modes": {"currentModeId": "plan"},
                                   "models": {"currentModelId": "fake-model"}})
        elif method == "session/set_mode":
            self.respond(rid, {})
        elif method == "session/cancel":
            # 模拟 0.72.1：默认无此方法；--cancel-delay 时延迟返回以测 3s 兜底。
            if self.args.cancel_delay is None:
                self.error(rid, -32601, "Method not found")
            else:
                time.sleep(float(self.args.cancel_delay))
                self.respond(rid, {})
        elif method == "session/prompt":
            threading.Thread(target=self.run_prompt, args=(rid, params.get("sessionId")),
                             daemon=True).start()
        else:
            self.error(rid, -32601, f"Method not found: {method}")

    # ---- 场景 ----
    def run_prompt(self, rid, session_id: str) -> None:
        scenario = self.args.scenario
        if scenario == "permission":
            self.session_update(session_id, {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "需要审批："},
            })
            result = self.reverse_request("session/request_permission", {
                "sessionId": session_id,
                "toolCall": {"toolCallId": "tc-1", "title": "run shell"},
                "options": [
                    {"optionId": "allow", "kind": "allow_once", "name": "允许"},
                    {"optionId": "reject", "kind": "reject_once", "name": "拒绝"},
                ],
            })
            self.session_update(session_id, {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": f"审批结果 {result}"},
            })
            self.respond(rid, {"stopReason": "end_turn"})
            return

        if scenario == "exit_mid_turn":
            self.session_update(session_id, {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "部分输出后退出"},
            })
            time.sleep(0.05)
            os._exit(0)  # 不返回即退出，测 RUNTIME_EXITED

        if scenario == "error":
            self.session_update(session_id, {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "即将出错"},
            })
            self.error(rid, -32603, "模拟内部错误")
            return

        if scenario == "never_end":
            i = 0
            delay = max(self.args.delay_ms, 200) / 1000.0
            while True:
                self.session_update(session_id, {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"持续输出 {i} "},
                })
                i += 1
                time.sleep(delay)

        if scenario == "unknown":
            # 注入未知 sessionUpdate：应映射为 unknown 且不中断流（TC-M1-032）。
            self.session_update(session_id, {"sessionUpdate": "totally_unknown", "foo": "bar"})
            self.session_update(session_id, {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "未知事件之后仍继续"},
            })
            self.respond(rid, {"stopReason": "end_turn"})
            return

        # normal / slow / burst
        delay = self.args.delay_ms / 1000.0
        if scenario == "slow" and delay == 0:
            delay = 0.3
        # 工具事件（normal / burst）
        self.session_update(session_id, {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-1", "title": "read_file", "kind": "read", "status": "in_progress",
        })
        chunk = "x" * max(1, self.args.chunk_size)
        for i in range(max(1, self.args.total_chunks)):
            self.session_update(session_id, {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": f"[{i}]{chunk}"},
            })
            if delay:
                time.sleep(delay)
        self.session_update(session_id, {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-1", "title": "read_file", "kind": "read", "status": "completed",
        })
        self.respond(rid, {"stopReason": "end_turn"})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fake_acp")
    parser.add_argument("--acp", action="store_true", help="ACP 模式（由运行时追加）")
    parser.add_argument("--scenario", default="normal",
                        choices=["normal", "slow", "burst", "error", "exit_mid_turn",
                                 "permission", "never_end", "unknown"])
    parser.add_argument("--chunk-size", type=int, default=8)
    parser.add_argument("--delay-ms", type=int, default=0)
    parser.add_argument("--total-chunks", type=int, default=3)
    parser.add_argument("--cancel-delay", type=float, default=None)
    parser.add_argument("--no-load", action="store_true", help="关闭 session/load 支持")
    parser.add_argument("--load-replay-text", default=None,
                        help="在 session/load 期间模拟历史消息回放")
    parser.add_argument("--record-frames", default=None)
    return parser


def main() -> None:
    args, _unknown = build_parser().parse_known_args()
    FakeAcp(args).run()


if __name__ == "__main__":
    main()
