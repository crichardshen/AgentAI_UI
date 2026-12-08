"""测量单个 gemini --acp 常驻进程树的 RSS（校准 M1 并发上限，AC 参考）。"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from common import process, rpc  # noqa: E402


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _resolve(cli: str = "gemini") -> list[str]:
    parts = shlex.split(cli)
    prog = parts[0]
    has_sep = os.path.sep in prog or (os.path.altsep and os.path.altsep in prog)
    if not has_sep:
        r = shutil.which(prog)
        if r:
            parts[0] = r
    return parts + ["--acp"]


async def main(cwd: str) -> int:
    _force_utf8()
    cmd = _resolve()
    proc = await process.start_process(cmd, cwd=cwd)
    client = rpc.JsonRpcClient(proc)
    await client.start()
    await client.request(
        "initialize",
        {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
        },
        timeout=15,
    )
    print("[initialize] OK，测量 node 进程树 RSS…\n")

    ps = (
        "Get-CimInstance Win32_Process -Filter \"name='node.exe'\" | "
        "Where-Object { $_.CommandLine -match 'gemini' } | "
        "Measure-Object -Property WorkingSetSize -Sum -Maximum | "
        "Select-Object Count,Sum,Maximum | ConvertTo-Json"
    )
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
    )
    print("[gemini node 进程 RSS 统计]")
    print(out.stdout)

    await process.terminate_tree(proc)
    return 0


if __name__ == "__main__":
    cwd = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else ".")
    raise SystemExit(asyncio.run(main(cwd)))
