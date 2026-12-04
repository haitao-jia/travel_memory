"""MCP Client：每个 Server 一个常驻任务，冷启动只付一次

== 这个文件干什么 ==

规划 Agent 要写一份行程，得同时知道：杭州这几天什么天气、有哪几个景点、住哪儿、
从哪出发怎么到、大概花多少钱、有没有过来人经验。这四件事分别由 4 个 MCP Server
负责，本文件负责**把请求送出去、把结果收回来**。

一句话：Client 是总机，不是业务。它不做"先查谁、查几个、查不到怎么办"的决策，
那是 `app/services/planning` 的事。

== 铁律：不许 import server ==

错误示范（绝对禁止）：
    from app.infrastructure.mcp.servers.attraction import search_attractions
    data = search_attractions(city="杭州")

看着最省事，但这会让项目里最有价值的卖点失效：
  1. 3 个 server 挤进同一个进程、共享一把 GIL，"并行"变成"排队"，gather 也快不起来；
  2. server 再也不能换成远程进程 / 另一个容器，架构退化成单体；
  3. `client.py` 与各 server 内部实现强耦合，改一个函数签名就编译不过。

所以这里只允许走协议：`session.call_tool("search_attractions", {...})`。

== 为什么现在改成"每个 server 一个常驻任务"（supervisor 模式）==

旧写法是"每次调用都 `async with MCPClient()`"：一次规划链路里 fetch 会被调 2 次
（gather_info / enrich_spots），每调一次就把 server 子进程全重启一遍。
`stdio_client` 每次都要起一个新解释器 + 导入依赖，实测 2~4 秒；`guide_rag` 还要预热
bge（30.9 秒）。更糟的是旧版 `open()` 是 `for name in names` **串行**建连，
3 个 server 排队起，所以"并行查询"其实被启动阶段吃掉了。

新写法：每个 server 由一个**自己的任务**全程持有连接 —— 该任务负责
"起进程 → 握手 → 死循环收活干活 → 退出时关进程"。上层只往它的队列里塞请求。

这样换来四件事：
  1. 冷启动从"每次 fetch 一遍"变成"服务启动时一遍"，之后请求路径上 0 冷启动；
  2. 3 个 server 可以**并发**启动（各在自己的任务里进/出，不违反 anyio 的规则）；
  3. 某个 server 挂了就是它那个任务结束，下次调用自动重建 —— 不需要维护一堆失效连接；
  4. `guide_rag` 可以设空闲 TTL（10 分钟没人用就自己关，省 1.3GB 权重）。

== 那个 anyio 的坑，为什么必须"一个任务一个连接" ==

`stdio_client` 内部是 anyio 的 cancel scope：**进入和退出必须在同一个任务里**。
旧代码靠"所有连接都在同一个任务里按顺序进、按倒序退"来满足这条（所以那时 aclose
必须 reversed）。但那条规则同时把"并发建连"堵死了：用 gather 建连，4 个 enter 落在
4 个任务，关闭时就报
`Attempted to exit a cancel scope that isn't the current task's current cancel scope`。

supervisor 模式让每个连接从生到死都在它自己的任务里，于是并发和正确性同时拿到。

== 并行怎么用 ==

    calls = [
        ("weather", "get_weather", {"city": "杭州", "travel_date": "2026-11-20"}),
        ("attraction", "search_attractions", {"city": "杭州", "max_ticket": 0}),
    ]
    results = await client.call_tools_parallel(calls)

两条请求同时塞进两个不同的队列，各自由自己的 server 进程处理，总耗时 ≈ 最慢那一次。
每个结果都是统一的 `{"ok", "server", "tool", "data", "error", "elapsed_ms"}`，
一个 server 挂了不会带走其他 —— `call_tool` 内部把异常收成 `ok=False`。

== 谁在用 ==

- `app/services/planning/tools.py`：进程级单例 `shared()`，全服务共用一个 Client；
- `app/main.py` 的 lifespan：启动时后台预热、关闭时 aclose；
- `scripts/run_mcp_servers.py --check`：`async with MCPClient()` 冒烟各 server。

== 怎么单独跑 ==

    python -m app.infrastructure.mcp.client --tools      # 列出 server 的工具
    python -m app.infrastructure.mcp.client --demo       # 2 个快 server 串行 vs 并行计时
    python -m app.infrastructure.mcp.client --demo --all # 连 3 个（含 guide_rag，慢、占内存）
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from collections.abc import Sequence
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Self

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from typing_extensions import TypedDict

logger = logging.getLogger(__name__)

# 项目根：本文件在 app/infrastructure/mcp/client.py，往上 4 层就是 travel-agent/
_PROJECT_ROOT = Path(__file__).resolve().parents[3]

# server 名字 → 模块路径。名字是业务层用的短名，模块路径是 stdio 起进程用的。
_SERVERS: dict[str, str] = {
    "weather": "app.infrastructure.mcp.servers.weather",
    "attraction": "app.infrastructure.mcp.servers.attraction",
    "guide_rag": "app.infrastructure.mcp.servers.guide_rag",
}

# 不参与启动预热的 server：guide_rag 要加载 1.3GB 的 bge，启动就拉起来会让服务开机变慢，
# 而它只在 _enrich_spots 那一步用得上（按景点名逐条检索攻略），所以改成"第一次真要用时才连"。
_LAZY_SERVERS: frozenset[str] = frozenset({"guide_rag"})

# 没人用多久就自己关（0 = 常驻不退）。guide_rag 占内存最多，给它十分钟。
_IDLE_TTL: dict[str, float] = {"guide_rag": 600.0}

# 握手超时给得宽：guide_rag 启动要预热 bge，实测 30.9 秒才开始响应 initialize。
# 按"秒级"卡超时会把一个正常的慢启动判成失败。
_INIT_TIMEOUT = 90.0

# 单次工具调用超时默认 30 秒；guide_rag 单给 90 秒（首次检索还要再走一遍编码）
_DEFAULT_CALL_TIMEOUT = 30.0
_SLOW_SERVERS: dict[str, float] = {"guide_rag": 90.0}

# 一个 server 挂了之后，多久之内不再尝试重建。太短会把"Milvus 没起"这类
# 确定性失败变成每次请求都白等 30 秒；太长又会让偶发故障恢复得慢。
_FAILURE_BACKOFF = 30.0

# 上层等结果的兜底时间：worker 内部已经有自己的超时，这里只是防"任务死了但没人回信"。
_WAIT_GRACE = 5.0

# 关闭时等一个 server 任务自己退出的时间
_CLOSE_TIMEOUT = 5.0


class ToolResult(TypedDict):
    """一次工具调用的统一返回。业务层只认这个形状，不关心是哪个 server。"""

    ok: bool
    server: str
    tool: str
    data: Any  # 成功时是 server 返回的 JSON（已 json.loads）
    error: str | None  # 失败时是 "异常类型: 说明"
    elapsed_ms: int  # 这次调用花了多久，用于日志和并行对比


class ServerInfo(TypedDict):
    """一个 server 的身份信息 + 它的工具清单。"""

    server: str
    module: str
    # [{"name":..., "description":..., "input_schema": {...}}]
    # input_schema 是给模型看的（tool calling 要用），业务层代码用不到
    tools: list[dict[str, Any]]


class _Call:
    """一条排队中的请求：让哪个工具、传什么参数、超时多久、结果送回哪个信箱。"""

    __slots__ = ("args", "future", "timeout", "tool")

    def __init__(
        self,
        tool: str,
        args: dict[str, Any],
        timeout: float,
        future: asyncio.Future[ToolResult],
    ) -> None:
        self.tool = tool
        self.args = args
        self.timeout = timeout
        self.future = future


# ══════════════════════════════════════════════════════════════════
# 一个 server 的一生（supervisor 任务）
# ══════════════════════════════════════════════════════════════════


class _Worker:
    """一个 server 的常驻任务。

    职责边界：它只管"这个进程还活着、请求来了就干活、没请求就等着、撑不住了就散"。
    它不知道自己要干的活是查天气还是查酒店 —— 那也是业务层的事。
    """

    def __init__(self, name: str, idle_ttl: float) -> None:
        self.name = name
        self.idle_ttl = idle_ttl  # 0 = 常驻不退
        self.queue: asyncio.Queue[_Call | None] = asyncio.Queue()
        self.ready = asyncio.Event()  # 握手完成（或已确定失败）时置位
        self.failure: str | None = None  # 非 None = 这个 server 当前不可用
        self.tools: list[dict[str, Any]] = []
        self.boot_ms = 0  # 这次冷启动花了多久
        self.calls = 0  # 复用次数（优化到底有没有效果的证据）
        self.task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """在**当前**事件循环里拉起任务。必须是 async 上下文里调。"""
        self.task = asyncio.create_task(self._run(), name=f"mcp-{self.name}")

    @property
    def alive(self) -> bool:
        """任务还在跑、且没有被标记成失败 —— 就可以直接复用。"""
        return self.task is not None and not self.task.done() and self.failure is None

    async def _run(self) -> None:
        """任务主体：起进程 → 握手 → 循环干活 →（空闲超时 / 出错）退出。"""
        try:
            # 这个 async with 让连接的进/出都发生在**本任务**里，满足 anyio 的 cancel scope 规则
            async with AsyncExitStack() as stack:
                params = StdioServerParameters(
                    command=sys.executable,  # 用当前解释器：绝对路径、依赖齐全，不用猜
                    args=["-m", _SERVERS[self.name]],
                    cwd=str(_PROJECT_ROOT),  # server 里 from app... 的 import 需要项目根
                    env=dict(os.environ),  # 继承 .env / 离线开关 / PATH
                )
                started = time.perf_counter()
                read, write = await stack.enter_async_context(stdio_client(params))
                session = await stack.enter_async_context(ClientSession(read, write))
                await asyncio.wait_for(session.initialize(), timeout=_INIT_TIMEOUT)
                self.tools = await _fetch_tool_list(session)
                self.boot_ms = _ms_since(started)
                logger.info(
                    "server「%s」常驻就绪，冷启动 %dms，工具 %d 个",
                    self.name,
                    self.boot_ms,
                    len(self.tools),
                )
                # 先置位再循环：等待者从这一刻起可以直接往队列塞请求
                self.ready.set()

                while True:
                    call = await self._next()
                    if call is None:
                        logger.info("server「%s」空闲 %d 秒，主动关闭", self.name, int(self.idle_ttl))
                        break
                    if not await self._serve(session, call):
                        break  # 连接已经不可信（超时或异常），退出让上层下次重建

            # 走到这里说明是"正常退出"，不是异常：保留 failure=None，外层会重建
        except asyncio.CancelledError:
            # 关闭时被 cancel：属于预期路径，交给 finally 收尾后原样抛出
            raise
        except Exception as exc:
            self.failure = f"{type(exc).__name__}: {exc}"
            logger.error("server「%s」异常退出：%s", self.name, self.failure)
        finally:
            # 队列里还没送出去的请求不能就这么消失，否则调用方会一直等
            self._fail_pending()
            # 已经置位过就无影响；没置位（启动阶段就失败）时靠它把等待者唤醒
            self.ready.set()

    async def _next(self) -> _Call | None:
        """等下一个请求；给了 idle_ttl 的 server 等到超时就返回 None（表示该收摊了）。"""
        if self.idle_ttl <= 0:
            return await self.queue.get()
        try:
            async with asyncio.timeout(self.idle_ttl):
                return await self.queue.get()
        except TimeoutError:
            return None

    async def _serve(self, session: ClientSession, call: _Call) -> bool:
        """执行一条请求。返回 False = 连接不可信，本任务应该收摊。"""
        started = time.perf_counter()
        try:
            raw = await asyncio.wait_for(
                session.call_tool(call.tool, dict(call.args)),
                timeout=call.timeout,
            )
        except TimeoutError:
            msg = f"TimeoutError: 调用 {call.tool} 超过 {call.timeout:.0f} 秒，连接已重置"
            self._finish(call, _failed(self.name, call.tool, msg, started))
            self.failure = msg
            return False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            self._finish(call, _failed(self.name, call.tool, msg, started))
            self.failure = msg
            return False

        self.calls += 1
        self._finish(call, _from_raw(self.name, call.tool, raw, started))
        return True

    @staticmethod
    def _finish(call: _Call, result: ToolResult) -> None:
        """把结果交回去。上层可能已经等急了、把 future 取消掉，那种情况直接丢。"""
        if not call.future.done():
            call.future.set_result(result)

    def _fail_pending(self) -> None:
        """退出前把队列排空：每条都回一个带原因的失败，绝不让调用方挂死。"""
        reason = self.failure or f"server「{self.name}」已关闭"
        while True:
            try:
                item = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            if item is not None:
                self._finish(item, _failed(self.name, item.tool, reason, time.perf_counter()))


# ══════════════════════════════════════════════════════════════════
# Client：上层的唯一入口
# ══════════════════════════════════════════════════════════════════


class MCPClient:
    """4 个 MCP Server 的统一入口（每个 server 背后一个常驻任务）。

    用法：
        client = shared()                      # 进程级单例，见文件末尾
        await client.warm()                    # 服务启动时预热（后台调，别挡启动）
        await client.call_tool("weather", "get_weather", {...})
        await client.aclose()                  # 服务关闭时收摊
    """

    def __init__(self, *, timeout: float = _DEFAULT_CALL_TIMEOUT) -> None:
        self._timeout = timeout
        self._workers: dict[str, _Worker] = {}
        # 每个 server 一把建连锁：两个请求同时首访时，别各起一套进程
        self._locks: dict[str, asyncio.Lock] = {}
        # server → (失败原因, 失败时刻)。带退避，避免对着一个死掉的 server 反复等超时
        self._failures: dict[str, tuple[str, float]] = {}
        self._closed = False

    # ---------- 生命周期 ----------

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def warm(self, servers: Sequence[str] | None = None) -> list[str]:
        """预热：把非常驻的 server 并发拉起来，返回真正就绪的名字。

        设计上"并发"在这里才第一次生效 —— 每个 ensure 只是等自己那个任务 ready，
        而进/出都在各自任务里，所以不会踩 anyio 的跨任务坑。
        """
        names = (
            list(servers)
            if servers is not None
            else [name for name in _SERVERS if name not in _LAZY_SERVERS]
        )
        if not names:
            return []
        started = time.perf_counter()
        results = await asyncio.gather(*(self._ensure(name) for name in names), return_exceptions=True)
        ready: list[str] = []
        for name, item in zip(names, results, strict=True):
            if isinstance(item, BaseException):
                # 预热失败不致命：第一次真用它的时候 _ensure 还会再试一次（有退避）
                logger.warning("server「%s」预热失败，首次用到时再连：%s", name, item)
                continue
            ready.append(name)
        logger.info(
            "MCP 常驻预热完成：%d/%d 就绪，共 %dms %s",
            len(ready),
            len(names),
            _ms_since(started),
            ready,
        )
        return ready

    async def aclose(self) -> None:
        """关掉所有常驻任务（也就是退出那些 server 子进程）。可重复调用。

        并发发"收摊"信号再逐个等，不需要倒序 —— 每个连接都在自己的任务里进/出，
        已经不存在旧版"嵌套 cancel scope 必须 LIFO 退出"的问题了。
        """
        if self._closed:
            return
        self._closed = True
        workers = [worker for worker in self._workers.values() if worker.task is not None]
        for worker in workers:
            worker.queue.put_nowait(None)  # None 就是收摊信号
        for worker in workers:
            await _stop(worker)
        self._workers.clear()
        self._failures.clear()

    def stats(self) -> dict[str, dict[str, Any]]:
        """每个 server 的运行状况。用来证明"冷启动只付一次"确实生效了。"""
        return {
            name: {
                "alive": worker.alive,
                "boot_ms": worker.boot_ms,
                "calls": worker.calls,
                "tools": len(worker.tools),
                "idle_ttl": worker.idle_ttl,
            }
            for name, worker in self._workers.items()
        }

    # ---------- 建连 ----------

    def _lock(self, server: str) -> asyncio.Lock:
        lock = self._locks.get(server)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[server] = lock
        return lock

    def _alive(self, server: str) -> _Worker | None:
        worker = self._workers.get(server)
        return worker if worker is not None and worker.alive else None

    def _spawn(self, server: str) -> _Worker:
        """建一个新 worker 并拉起它的任务。调用方必须持有该 server 的锁。"""
        worker = _Worker(server, _IDLE_TTL.get(server, 0.0))
        self._workers[server] = worker
        self._failures.pop(server, None)  # 重建意味着上一次的失败记录作废
        worker.start()
        return worker

    async def _ensure(self, server: str) -> _Worker:
        """要一个能用的 worker：有活的就复用，没有就（加锁）建一个，然后等它 ready。"""
        if self._closed:
            msg = "MCPClient 已关闭，不能再调用"
            raise RuntimeError(msg)
        if server not in _SERVERS:
            msg = f"未知 server：{server}，可选：{sorted(_SERVERS)}"
            raise ValueError(msg)

        worker = self._alive(server)
        if worker is None:
            async with self._lock(server):
                # 双重检查：等锁的那会儿，前一个请求可能已经把 server 建好了
                worker = self._alive(server)
                if worker is None:
                    detail, since = self._failures.get(server, ("", 0.0))
                    if detail and time.monotonic() - since < _FAILURE_BACKOFF:
                        msg = f"{detail}（{_FAILURE_BACKOFF:.0f} 秒内不重试）"
                        raise RuntimeError(msg)
                    worker = self._spawn(server)

        # 在锁外等握手：别的 server 不该被这一家的慢启动堵住
        await worker.ready.wait()
        if worker.failure is not None:
            # ready 前就失败 = 起不来（端口占用、依赖缺失、Milvus 没起…），记下来做退避
            self._failures[server] = (worker.failure, time.monotonic())
            msg = worker.failure
            raise RuntimeError(msg)
        return worker

    async def open(self, servers: Sequence[str] | None = None) -> list[ServerInfo]:
        """连接指定 server（默认全部），返回每个 server 的名字和工具清单。

        并发建连之后，3 个 server 的总耗时 ≈ 最慢那个的启动时间，而不是四次相加；
        单个 server 起不来不会拦住建连流程：记进 `_failures`，其它照常用。
        """
        names = list(servers) if servers is not None else list(_SERVERS)
        unknown = [name for name in names if name not in _SERVERS]
        if unknown:
            msg = f"未知 server：{unknown}，可选：{sorted(_SERVERS)}"
            raise ValueError(msg)

        results = await asyncio.gather(*(self._ensure(name) for name in names), return_exceptions=True)
        infos: list[ServerInfo] = []
        for name, item in zip(names, results, strict=True):
            if isinstance(item, BaseException):
                logger.error("server「%s」连接失败：%s", name, item)
                continue
            infos.append({"server": name, "module": _SERVERS[name], "tools": item.tools})
        return infos

    # ---------- 查询 ----------

    async def list_tools(self, server: str) -> list[dict[str, Any]]:
        """列出某 server 的工具；没连过的会现连。一般用 open() 的缓存就够。"""
        worker = await self._ensure(server)
        return worker.tools

    # ---------- 调用 ----------

    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> ToolResult:
        """调一个工具。**不抛异常**：失败也返回 `ok=False` 的结构化结果。

        为什么不抛：规划 Agent 并行查几件事，其中一个挂了应该降级
        （"这城市攻略没查到，先按景点和天气排"），而不是整条链路断掉。
        """
        started = time.perf_counter()
        limit = timeout or _SLOW_SERVERS.get(server, self._timeout)
        try:
            worker = await self._ensure(server)
        except Exception as exc:
            logger.warning("server「%s」当前不可用：%s", server, exc)
            return _failed(server, tool, f"{type(exc).__name__}: {exc}", started)

        future: asyncio.Future[ToolResult] = asyncio.get_running_loop().create_future()
        worker.queue.put_nowait(_Call(tool, dict(arguments or {}), limit, future))
        try:
            return await asyncio.wait_for(future, timeout=limit + _WAIT_GRACE)
        except TimeoutError:
            # worker 内部超时会给结果；这里超时说明任务本身不在了（崩溃 / 被关）
            return _failed(
                server,
                tool,
                f"TimeoutError: 等了 {limit + _WAIT_GRACE:.0f} 秒没收到「{server}」的返回",
                started,
            )
        except asyncio.CancelledError:
            raise

    async def call_tools_parallel(
        self,
        calls: Sequence[tuple[str, str, dict[str, Any]]],
        *,
        timeout: float | None = None,
    ) -> list[ToolResult]:
        """同时调多个工具，按传入顺序返回结果。

        不同 server 有各自的常驻进程和队列，互不阻塞；
        同一个 server 的多个调用会排在同一个队列里顺序执行（stdio 本来就是一条管道）。
        """
        if not calls:
            return []
        tasks = [
            asyncio.create_task(self.call_tool(server, tool, args, timeout=timeout))
            for server, tool, args in calls
        ]
        started = time.perf_counter()
        results = await asyncio.gather(*tasks)
        logger.info("并行调用 %d 个工具完成，总耗时 %dms", len(results), _ms_since(started))
        return list(results)


async def _stop(worker: _Worker) -> None:
    """让一个 server 任务停下来：先礼后兵（等 self 退出，不行再 cancel）。"""
    task = worker.task
    if task is None or task.done():
        return
    try:
        # shield：wait_for 超时不该把任务连带取消掉，否则 cancel 逻辑就没机会走
        await asyncio.wait_for(asyncio.shield(task), timeout=_CLOSE_TIMEOUT)
    except TimeoutError:
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=_CLOSE_TIMEOUT)
        except (TimeoutError, asyncio.CancelledError):
            logger.warning("server「%s」没在 %.0f 秒内停下，放弃等待", worker.name, _CLOSE_TIMEOUT)
        except Exception:  # 关闭失败不影响退出
            logger.warning("关闭 server「%s」时出错，忽略", worker.name, exc_info=True)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("关闭 server「%s」时出错，忽略", worker.name, exc_info=True)


# ══════════════════════════════════════════════════════════════════
# 进程级单例：整个服务只养这一套常驻任务
# ══════════════════════════════════════════════════════════════════

_SHARED: MCPClient | None = None


def shared() -> MCPClient:
    """拿全服务共用的那个 Client（第一次调用时创建）。

    为什么是普通函数而不是 async：函数体里没有任何 await，
    在单线程 asyncio 里"检查 None + 赋值"之间不可能被别的协程插进来，
    所以它天然原子，不需要再加锁。
    """
    global _SHARED
    if _SHARED is None:
        _SHARED = MCPClient()
    return _SHARED


def reset_shared() -> None:
    """丢掉单例（只给调试和自检用：换一个干净的事件循环时，旧单例里的连接已经不能用了）。"""
    global _SHARED
    _SHARED = None


# ══════════════════════════════════════════════════════════════════
# 结果解析
# ══════════════════════════════════════════════════════════════════


def _ms_since(started: float) -> int:
    """从计时点到现在的毫秒数。"""
    return int((time.perf_counter() - started) * 1000)


def _first_text(raw: Any) -> str | None:
    """取返回内容里的第一段文本。"""
    for item in getattr(raw, "content", []):
        text = getattr(item, "text", None)
        if text:
            return str(text)
    return None


def _decode_payload(raw: Any) -> Any:
    """把 MCP 返回解成 Python 对象。

    FastMCP 会把工具返回的 dict 序列化成 JSON 字符串塞进 content[0].text，
    所以这里优先 json 解析；解析不了（比如纯文本说明）就原样返回字符串。
    """
    text = _first_text(raw)
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _failed(server: str, tool: str, error: str, started: float) -> ToolResult:
    """造一条失败结果。所有失败路径都走这里，保证形状一致。"""
    return {
        "ok": False,
        "server": server,
        "tool": tool,
        "data": None,
        "error": error,
        "elapsed_ms": _ms_since(started),
    }


def _from_raw(server: str, tool: str, raw: Any, started: float) -> ToolResult:
    """把 MCP 的原始返回折成 ToolResult（工具自己报错也算失败）。"""
    if raw.isError:
        text = _first_text(raw) or "工具返回 isError 但没有说明"
        logger.warning("工具 %s.%s 报错：%s", server, tool, text)
        return _failed(server, tool, text, started)
    return {
        "ok": True,
        "server": server,
        "tool": tool,
        "data": _decode_payload(raw),
        "error": None,
        "elapsed_ms": _ms_since(started),
    }


async def _fetch_tool_list(session: ClientSession) -> list[dict[str, Any]]:
    """取工具清单：名字 + 完整说明 + 参数 schema。

    == 为什么现在要留 inputSchema ==
    旧版只留 name 和说明的第一行，理由是"原始 schema 对业务层没用"——业务层确实是
    代码在调，参数写死在调用点，schema 用不上。

    但 tool calling 换了消费方：现在是**模型**在挑工具、填参数，它必须知道
    "city 是必填的字符串""page_num 只到 4"。没有 schema 它只能靠参数名猜。
    所以 schema 要原样带回来，供上层生成 OpenAI function 定义时参考。

    description 也从"只留第一行"改成整段：FastMCP 把整个 docstring 放进 description，
    而里面的「参数：city 城市名…page_num 第几页 1~4」正是模型最需要的部分。
    """
    result = await session.list_tools()
    tools: list[dict[str, Any]] = []
    for tool in result.tools:
        desc = (tool.description or "").strip()
        # inputSchema 是 FastMCP 从函数签名生成的 JSON Schema，原样留着
        schema = tool.inputSchema if isinstance(tool.inputSchema, dict) else {}
        tools.append({"name": tool.name, "description": desc, "input_schema": schema})
    return tools


# ══════════════════════════════════════════════════════════════════
# 演示：串行 vs 并行计时 + 复用统计
# ══════════════════════════════════════════════════════════════════

# 2 个不依赖模型和 Milvus 的 server：起进程快、结果稳定，适合做耗时对比
_DEMO_SERVERS = ["weather", "attraction"]
# 演示用的日期必须跟着今天走：天气接口不返回过去的日期，写死一个固定日期
# 会让这个演示过几天就变成"必失败"，看不出复用到底有没有效果。
_DEMO_TODAY = datetime.now().astimezone().date()
_DEMO_DATE = (_DEMO_TODAY + timedelta(days=1)).isoformat()
_DEMO_CALLS: list[tuple[str, str, dict[str, Any]]] = [
    ("weather", "get_weather", {"city": "杭州", "travel_date": _DEMO_DATE}),
    ("attraction", "search_attractions", {"city": "杭州", "max_ticket": 0, "limit": 3}),
]

# 加上 guide_rag：完整还原一次"规划要写行程"时的 3 路并发
_ALL_CALLS: list[tuple[str, str, dict[str, Any]]] = [
    *_DEMO_CALLS,
    ("guide_rag", "search_guides", {"city": "杭州", "question": "西湖怎么安排一天", "top_k": 3}),
]


def _summarize(res: ToolResult) -> str:
    """把一条结果压成一行，方便在控制台看。"""
    if not res["ok"]:
        return f"失败 {res['error']}"
    data = res["data"]
    if isinstance(data, dict):
        for key in ("items", "days"):
            value = data.get(key)
            if isinstance(value, list):
                return f"返回 {len(value)} 条"
        if "total" in data:
            return f"total={data['total']}"
        if "condition" in data:
            return f"{data.get('condition')} {data.get('temp_low')}~{data.get('temp_high')}℃"
    return "OK"


def _print_boot(client: MCPClient) -> None:
    """打印每个 server 的冷启动耗时和复用次数。"""
    for name, row in client.stats().items():
        print(
            f"    {name:<14}冷启动 {row['boot_ms']:>6}ms   工具 {row['tools']:>2} 个   "
            f"已处理 {row['calls']} 次   空闲TTL {int(row['idle_ttl'])}s"
        )


async def _run_demo(full: bool = False) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    servers = list(_SERVERS) if full else _DEMO_SERVERS
    calls = _ALL_CALLS if full else _DEMO_CALLS
    print("=" * 66)
    print(f"MCP Client 演示：{len(calls)} 个工具，串行 vs 并行")
    print("=" * 66)

    async with MCPClient() as client:
        await client.open(servers)
        print(f"\n[1] 常驻就绪 {len(servers)} 个（冷启动只付这一次）：")
        _print_boot(client)

        print("\n[2] 串行（一个个来，连接已就绪）：")
        t0 = time.perf_counter()
        for server, tool, args in calls:
            res = await client.call_tool(server, tool, args)
            print(f"    {server}.{tool}  {res['elapsed_ms']}ms  {_summarize(res)}")
        serial_ms = _ms_since(t0)
        print(f"    串行总耗时 {serial_ms}ms")

        print("\n[3] 并行（asyncio.gather 同时塞进各自队列）：")
        t1 = time.perf_counter()
        results = await client.call_tools_parallel(calls)
        parallel_ms = _ms_since(t1)
        for res in results:
            print(f"    {res['server']}.{res['tool']}  {res['elapsed_ms']}ms  {_summarize(res)}")
        print(f"    并行总耗时 {parallel_ms}ms")

        print(
            f"\n[4] 对比：串行 {serial_ms}ms → 并行 {parallel_ms}ms，"
            f"快了 {serial_ms / max(parallel_ms, 1):.1f} 倍"
        )

        print("\n[5] 复用情况（第二轮之后不再有任何冷启动）：")
        _print_boot(client)

        bad = [r for r in results if not r["ok"]]
        if bad:
            print(f"    !! {len(bad)} 个调用失败：{[r['server'] for r in bad]}")
            return 1
    return 0


async def _run_list_tools(servers: Sequence[str]) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    async with MCPClient() as client:
        infos = await client.open(servers)
        total = 0
        for info in infos:
            print(f"\n{info['server']}  ({info['module']})")
            for tool in info["tools"]:
                total += 1
                # description 现在保留整段（可能多行），终端里只显示第一行
                desc = tool.get("description") or ""
                first = desc.splitlines()[0] if desc else ""
                print(f"  - {tool['name']}: {first[:60]}")
        print(f"\n合计 {len(infos)} 个 server / {total} 个工具")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="MCP Client 调试入口")
    parser.add_argument("--tools", action="store_true", help="列出 server 的工具清单")
    parser.add_argument("--demo", action="store_true", help="串行 vs 并行计时")
    parser.add_argument("--all", action="store_true", help="连全部 server（含 guide_rag）")
    args = parser.parse_args()

    servers = list(_SERVERS) if args.all else list(_DEMO_SERVERS)
    if args.tools:
        return asyncio.run(_run_list_tools(servers))
    if args.demo:
        return asyncio.run(_run_demo(full=args.all))
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
