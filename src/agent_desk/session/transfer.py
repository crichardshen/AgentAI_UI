"""会话导出与导入（M3 4.6）。

- 导出格式：``md``（front-matter + 按 Turn 分节 + 工具摘要表）/ ``jsonl``（事件归档原文，
  首行 meta）/ ``bundle``（zip：manifest.json + messages.jsonl + events.jsonl + session.md）；
- 下载名净化：去路径分隔符/控制字符/Windows 保留名/尾部空格点，长度 ≤ 100，
  走 ``filename*=UTF-8''``；
- 导入：仅接受本工具 bundle，校验 ``schema_version``、必填字段、单包 ≤ 50MB、文件 SHA-256、
  相对路径且不含 ``..``；冲突策略「新建 ID」不覆盖；失败整体回滚。
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from typing import Any
from urllib.parse import quote

from agent_desk.errors import AppError

BUNDLE_SCHEMA_VERSION = 1
BUNDLE_MAX_BYTES = 50 * 1024 * 1024
FILENAME_MAX = 100
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_filename(name: str, *, fallback: str = "session") -> str:
    """净化导出文件名（4.6）：去分隔符/控制字符/保留名/尾部空格点，限长 100。"""
    text = "".join(ch for ch in (name or "") if ch >= " " and ch != "\x7f")
    for ch in ("/", "\\", ":"):
        text = text.replace(ch, "_")
    text = text.strip().rstrip(". ")
    if text.split(".")[0].upper() in _WINDOWS_RESERVED:
        text = f"_{text}"
    text = text[:FILENAME_MAX].rstrip(". ")
    return text or fallback


def content_disposition(filename: str) -> str:
    """RFC 5987 下载头：ASCII 回退 + ``filename*=UTF-8''``。"""
    ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "download"
    return (
        f"attachment; filename=\"{ascii_name}\"; "
        f"filename*=UTF-8''{quote(filename, safe='')}"
    )


def _fence(text: str) -> str:
    """按内容自适应代码围栏：最长反引号串 +1，至少 3。"""
    longest = 0
    for run in re.findall(r"`+", text or ""):
        longest = max(longest, len(run))
    return "`" * max(3, longest + 1)


def _fmt_ts(ts: Any) -> str:
    if not ts:
        return ""
    try:
        from datetime import UTC, datetime

        return datetime.fromtimestamp(float(ts), tz=UTC).isoformat()
    except (ValueError, OSError, OverflowError):
        return str(ts)


def tools_from_events(event_rows: list[dict]) -> dict[str | None, list[dict]]:
    """从工具事件还原每个 Turn 的工具摘要（取每个 tool_call_id 的最后状态）。"""
    latest: dict[str, dict] = {}
    order: list[str] = []
    for row in event_rows:
        try:
            payload = json.loads(row.get("payload_json") or "{}")
        except (ValueError, TypeError):
            continue
        tcid = payload.get("tool_call_id")
        if not tcid:
            continue
        if tcid not in latest:
            order.append(tcid)
        latest[tcid] = {
            "tool_call_id": tcid,
            "turn_id": row.get("turn_id"),
            "title": payload.get("title") or payload.get("kind") or "tool",
            "kind": payload.get("kind"),
            "status": payload.get("status"),
            "duration_ms": payload.get("duration_ms"),
            "target": _tool_target(payload),
        }
    grouped: dict[str | None, list[dict]] = {}
    for tcid in order:
        item = latest[tcid]
        grouped.setdefault(item["turn_id"], []).append(item)
    return grouped


def _tool_target(payload: dict) -> str:
    raw = payload.get("raw_input")
    if isinstance(raw, dict):
        for key in ("file_path", "path", "file", "command", "pattern", "url"):
            if raw.get(key):
                return str(raw[key])
    locs = payload.get("locations")
    if isinstance(locs, list) and locs:
        first = locs[0]
        if isinstance(first, dict):
            return str(first.get("path") or first.get("uri") or "")
        return str(first)
    return ""


def render_markdown(meta: dict, turns: list[dict], messages: list[dict],
                    tools_by_turn: dict[str | None, list[dict]]) -> str:
    """生成 Markdown：front-matter + 按 Turn 分节（消息 + 工具摘要表）。"""
    lines: list[str] = ["---"]
    for key in ("id", "title", "cwd", "model", "approval_mode", "status"):
        lines.append(f"{key}: {meta.get(key, '')}")
    lines.append(f"created_at: {_fmt_ts(meta.get('created_at'))}")
    lines.append(f"updated_at: {_fmt_ts(meta.get('updated_at'))}")
    lines.append(f"messages: {len(messages)}")
    lines.append("---")
    lines.append("")
    lines.append(f"# {meta.get('title') or '未命名会话'}")
    lines.append("")

    by_turn: dict[str | None, list[dict]] = {}
    for msg in messages:
        by_turn.setdefault(msg.get("turn_id"), []).append(msg)
    for turn in turns:
        lines.append(f"## Turn {turn.get('seq')}")
        lines.append("")
        if turn.get("prompt"):
            lines.append("**用户**")
            lines.append("")
            fence = _fence(turn["prompt"])
            lines.append(f"{fence}text")
            lines.append(str(turn["prompt"]))
            lines.append(fence)
            lines.append("")
        for msg in by_turn.get(turn.get("id"), []):
            if msg.get("role") == "user" and msg.get("content") == turn.get("prompt"):
                continue  # 已在 prompt 中呈现
            label = "助手" if msg.get("role") == "assistant" else msg.get("role")
            lines.append(f"**{label}**")
            lines.append("")
            fence = _fence(msg.get("content") or "")
            lines.append(f"{fence}text")
            lines.append(str(msg.get("content") or ""))
            lines.append(fence)
            lines.append("")
        tools = tools_by_turn.get(turn.get("id")) or []
        if tools:
            lines.append("| 工具 | 状态 | 耗时(ms) | 目标 |")
            lines.append("| --- | --- | --- | --- |")
            for t in tools:
                dur = t.get("duration_ms")
                lines.append(
                    f"| {t.get('title')} | {t.get('status')} | "
                    f"{'' if dur is None else dur} | {t.get('target')} |"
                )
            lines.append("")
    # 无 Turn 归属的消息（如上下文摘要）兜底输出
    orphans = by_turn.get(None) or []
    if orphans:
        lines.append("## 其它消息")
        lines.append("")
        for msg in orphans:
            fence = _fence(msg.get("content") or "")
            lines.append(f"{fence}text")
            lines.append(str(msg.get("content") or ""))
            lines.append(fence)
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_jsonl(meta: dict, event_lines: list[dict]) -> str:
    """事件归档原文：首行 meta，其后 seq/type/payload/ts。"""
    out = [json.dumps({"meta": meta}, ensure_ascii=False)]
    for ev in event_lines:
        out.append(json.dumps(
            {"seq": ev.get("id"), "type": ev.get("type"),
             "payload": ev.get("payload"), "ts": ev.get("ts")},
            ensure_ascii=False,
        ))
    return "\n".join(out) + "\n"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_bundle(*, app_version: str, meta: dict, messages: list[dict],
                 event_lines: list[str], session_md: str) -> bytes:
    """组装 bundle（zip）：manifest.json + messages.jsonl + events.jsonl + session.md。"""
    files: dict[str, bytes] = {}
    messages_jsonl = "\n".join(json.dumps(m, ensure_ascii=False) for m in messages)
    files["messages.jsonl"] = (messages_jsonl + "\n").encode("utf-8") if messages else b""
    files["events.jsonl"] = (
        ("\n".join(event_lines) + "\n").encode("utf-8") if event_lines else b""
    )
    files["session.md"] = session_md.encode("utf-8")
    manifest = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "app_version": app_version,
        "session": meta,
        "files": [
            {"name": name, "sha256": _sha256(data), "size": len(data)}
            for name, data in sorted(files.items())
        ],
    }
    files["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def parse_bundle(data: bytes) -> dict:
    """校验并解析 bundle；任何不合规抛 ``IMPORT_SCHEMA_MISMATCH``。"""
    if len(data) > BUNDLE_MAX_BYTES:
        raise AppError("IMPORT_TOO_LARGE", http_status=413)
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise AppError("IMPORT_SCHEMA_MISMATCH", "不是有效的 bundle 包") from exc
    with zf:
        names = zf.namelist()
        for name in names:
            if name.startswith("/") or ".." in name.split("/"):
                raise AppError("IMPORT_SCHEMA_MISMATCH", "包内含非法路径")
        try:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        except (KeyError, ValueError, UnicodeDecodeError) as exc:
            raise AppError("IMPORT_SCHEMA_MISMATCH", "缺少或损坏的 manifest.json") from exc
        if not isinstance(manifest, dict):
            raise AppError("IMPORT_SCHEMA_MISMATCH", "manifest 格式不正确")
        if manifest.get("schema_version") != BUNDLE_SCHEMA_VERSION:
            raise AppError("IMPORT_SCHEMA_MISMATCH", "schema_version 不匹配")
        if not isinstance(manifest.get("session"), dict):
            raise AppError("IMPORT_SCHEMA_MISMATCH", "manifest.session 缺失")
        files = manifest.get("files")
        if not isinstance(files, list) or not files:
            raise AppError("IMPORT_SCHEMA_MISMATCH", "manifest.files 缺失")
        for entry in files:
            name = entry.get("name") if isinstance(entry, dict) else None
            if not name or name.startswith("/") or ".." in str(name).split("/"):
                raise AppError("IMPORT_SCHEMA_MISMATCH", "文件清单含非法路径")
            try:
                blob = zf.read(name)
            except KeyError as exc:
                raise AppError("IMPORT_SCHEMA_MISMATCH", f"缺少文件 {name}") from exc
            if entry.get("sha256") and _sha256(blob) != entry["sha256"]:
                raise AppError("IMPORT_SCHEMA_MISMATCH", f"校验和不符: {name}")
        messages = _parse_messages(zf.read("messages.jsonl") if "messages.jsonl" in names else b"")
        events = zf.read("events.jsonl").decode("utf-8") if "events.jsonl" in names else ""
    return {"manifest": manifest, "messages": messages, "events": events}


def _parse_messages(blob: bytes) -> list[dict]:
    out: list[dict] = []
    for line in blob.decode("utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError as exc:
            raise AppError("IMPORT_SCHEMA_MISMATCH", "messages.jsonl 解析失败") from exc
        if not isinstance(item, dict) or "role" not in item or "content" not in item:
            raise AppError("IMPORT_SCHEMA_MISMATCH", "messages.jsonl 缺少必填字段")
        out.append(item)
    return out
