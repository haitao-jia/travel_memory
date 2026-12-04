"""独立启动 MCP Server（调试用）

== 为什么需要这个脚本 ==

server 默认走 stdio：只能被 client 的管道"喂"，人手动是试不出来的。
想在 MCP Inspector 或浏览器里点着看，就得把同一个 server 换成 SSE（HTTP）起。

做法是用 `python -c` 先 import 那个 server 模块，把端口写进 `mcp.settings.port`，
再 `mcp.run(transport="sse")`。
端口由父进程用 **argv** 传进去，不能用 `FASTMCP_PORT` 环境变量——FastMCP 的 host/port
是**构造参数的默认值**（`FastMCP("weather")` → 8000），环境变量它根本不读，两个子进程
会一起抢 8000（实测踩过）。
好处：**不用改 3 个 server 的源码**，它们照旧默认 stdio，SSE 只是本脚本的临时开关。

一个 server 一个进程一个端口，互不抢 GIL；Ctrl+C 一起收工。

== 用法 ==

    python scripts/run_mcp_servers.py --list                  # 看端口分配
    python scripts/run_mcp_servers.py --sse weather           # 单个，SSE 起在 9100
    python scripts/run_mcp_servers.py --sse weather,attraction
    python scripts/run_mcp_servers.py --sse all               # 3 个全起（guide_rag 占 1.4GB）
    python scripts/run_mcp_servers.py --check                 # stdio 冒烟一遍（走 client.py）
    python scripts/run_mcp_servers.py --check --skip guide_rag

== Inspector 怎么连 ==

    npx @modelcontextprotocol/inspector
    Transport 选 SSE，URL 填脚本打印出来的 http://127.0.0.1:9100/sse
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:  # 直接用 python scripts/xxx.py 运行时兜底
    sys.path.insert(0, str(_ROOT))

from app.infrastructure.mcp.client import _SERVERS, MCPClient

_DEFAULT_BASE_PORT = 9100

# 子进程里跑的东西：import 模块 → 改端口 →（guide_rag 要预热）→ 用 SSE 起服务。
#
# 为什么不用 FASTMCP_PORT 环境变量：FastMCP 的 host/port 来自**构造参数**的默认值
# （`FastMCP("weather")` → port=8000），不读 Settings 的 env，实测两个子进程会一起
# 抢 8000 端口。所以这里直接改 `mcp.settings.port`，最稳。
_BOOTSTRAP = (
    "import importlib, sys;"
    "m = importlib.import_module(sys.argv[1]);"
    "m.mcp.settings.host = '127.0.0.1';"
    "m.mcp.settings.port = int(sys.argv[2]);"
    "w = getattr(m, '_warmup_model', None);"
    "w() if w else None;"
    "m.mcp.run(transport='sse')"
)


def _targets(raw: str) -> list[str]:
    """把 `all` 或 `weather,attraction` 解析成 server 名列表。"""
    if raw == "all":
        return list(_SERVERS)
    names = [n.strip() for n in raw.split(",") if n.strip()]
    unknown = [n for n in names if n not in _SERVERS]
    if unknown:
        msg = f"未知 server：{unknown}，可选：{sorted(_SERVERS)}"
        raise SystemExit(msg)
    return names


def _port_map(names: list[str], base: int) -> dict[str, int]:
    return {name: base + i for i, name in enumerate(names)}


def _cmd_list(base: int) -> int:
    print(f"{'server':<14}{'port':<8}module")
    ports = _port_map(list(_SERVERS), base)
    for name, port in ports.items():
        print(f"{name:<14}{port:<8}{_SERVERS[name]}")
    print("\n启动方式：python scripts/run_mcp_servers.py --sse <名字或 all>")
    return 0


def _spawn(name: str, port: int) -> subprocess.Popen[bytes]:
    """起一个 SSE 子进程：端口作为 argv 传进去，由 bootstrap 改 settings。"""
    return subprocess.Popen(
        [sys.executable, "-c", _BOOTSTRAP, _SERVERS[name], str(port)],
        cwd=str(_ROOT),
        env=dict(os.environ),
    )


def _probe(url: str, timeout: float) -> bool:
    """访问 /sse，能读到第一行事件就算起来了。

    ProxyHandler({}) 是必须的：本机 127.0.0.1:7897 有代理，会把手动验证搞坏。
    只读**一行**：SSE 首包是 `event: endpoint`，很短但连接不关，
    用 read(200) 会一直等满 200 字节，于是每轮都超时、最后误判 FAILED（实测踩过）。
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=2) as resp:
                line = resp.readline().decode("utf-8", "ignore")
                if "event" in line:
                    return True
        except (urllib.error.URLError, OSError, TimeoutError):
            pass
        time.sleep(1.0)
    return False


def _cmd_sse(names: list[str], base: int) -> int:
    ports = _port_map(names, base)
    procs: dict[str, subprocess.Popen[bytes]] = {}
    print(f"启动 {len(names)} 个 server（SSE）…")
    for name in names:
        procs[name] = _spawn(name, ports[name])
        print(f"  {name:<14}http://127.0.0.1:{ports[name]}/sse")

    # 探活：guide_rag 要预热 bge，给它 60 秒；其它 15 秒够
    print("\n等待就绪…")
    for name in names:
        limit = 60.0 if name == "guide_rag" else 15.0
        ok = _probe(f"http://127.0.0.1:{ports[name]}/sse", limit)
        code = procs[name].poll()
        if ok:
            print(f"  {name:<14}ready")
        elif code is not None:
            print(f"  {name:<14}FAILED（进程已退出，code={code}）")
        else:
            print(f"  {name:<14}FAILED（{limit:.0f}s 内没起来，看上面的日志）")

    print(
        "\nInspector：npx @modelcontextprotocol/inspector → Transport=SSE → 填上面的 URL"
        "\n按 Ctrl+C 全部停止。"
    )
    try:
        while True:
            for name, proc in procs.items():
                code = proc.poll()
                if code is not None:
                    print(f"\n[{name}] 进程已退出，code={code}")
                    procs.pop(name, None)
                    break
            if not procs:
                print("所有子进程都已退出。")
                return 1
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，正在停止…")
        for proc in procs.values():
            proc.terminate()
        for name, proc in procs.items():
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                print(f"  {name} 未在 5 秒内退出，已强杀")
        print("已全部停止。")
        return 0


async def _check_async(names: list[str]) -> int:
    """走真正的 stdio 协议，把选中的 server 冒烟一遍（借 client.py，不 import server）。"""
    async with MCPClient() as client:
        infos = await client.open(names)
        ready = {info["server"] for info in infos}
        for info in infos:
            tools = [t["name"] for t in info["tools"]]
            print(f"  {info['server']:<14}OK   {len(tools)} 个工具：{tools}")
        for name in names:
            if name not in ready:
                print(f"  {name:<14}FAILED")
        print(f"\n{len(ready)}/{len(names)} 个 server 通过")
        return 0 if ready == set(names) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="MCP Server 调试启动器")
    parser.add_argument("--list", action="store_true", help="列出 server 和端口分配")
    parser.add_argument("--sse", metavar="NAMES", help="以 SSE 启动（all 或逗号分隔的名字）")
    parser.add_argument("--check", action="store_true", help="用 stdio 冒烟一遍")
    parser.add_argument("--skip", default="", help="--check 时跳过的 server（逗号分隔）")
    parser.add_argument("--port", type=int, default=_DEFAULT_BASE_PORT, help="SSE 起始端口")
    args = parser.parse_args()

    if args.list:
        return _cmd_list(args.port)
    if args.check:
        skipped = _targets(args.skip) if args.skip else []
        names = [n for n in _SERVERS if n not in skipped]
        return asyncio.run(_check_async(names))
    if args.sse:
        return _cmd_sse(_targets(args.sse), args.port)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
