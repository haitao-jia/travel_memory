"""app/services/planning/shared/io.py —— 两个可替换的 IO 句柄

节点里不要直接写 chat_structured / MCPClient，统一走这里的 structured / fetch。
--selfcheck 就是把这两个名字换成假实现，整张图就能在无网络、无模型的情况下
跑通，真正验证"连线对不对"，而不是只验证 import 没爆。

调用方必须写 io.fetch(...)，不要写 from .io import fetch：
后者会把函数对象绑死，自检替换就失效了。

为什么这里不再每次新建客户端：
    MCP 的 server 是独立子进程，起一个要 2~4 秒（guide_rag 还要预热 bge 30.9 秒）。
    旧写法每次 fetch 都 `async with MCPClient()`，于是一次规划链路（2 次 fetch）
    就把几个子进程反复重启 2 遍。现在改成全服务共用一个常驻 Client：
    冷启动只发生在服务启动那一刻，之后每次 fetch 只是往队列里塞请求。
"""

from __future__ import annotations

from typing import Any

from app.infrastructure.llm.deepseek import Message, chat_structured
from app.infrastructure.mcp.client import shared


async def structured(messages: list[Message], schema: type[Any]) -> Any:
    """调 LLM 并按 schema 校验（薄包装，便于测试替换）。"""
    return await chat_structured(messages, schema)


async def fetch(calls: list[tuple[str, str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """并行调多个 MCP 工具，返回统一形状。

    复用全局常驻 Client：不在这里建连、也不在这里关连接。
    谁负责生命周期：`app/main.py` 的 lifespan —— 启动时 `warm()`，关闭时 `aclose()`。
    单个 server 不可用时 client 会返回 ok=False，这里只负责把结果收成 list，
    不因为一条失败就整体失败。
    """
    if not calls:
        return []
    # 注意：调 shared() 而不是在模块顶部 from ... import shared 拿实例，是为了
    # 让"取单例"这件事每次都走一遍，调试时 reset_shared() 后能立刻生效。
    results = await shared().call_tools_parallel(calls)
    return [dict(result) for result in results]


async def warm() -> list[str]:
    """服务启动时后台预热常驻 server（lifespan 调，失败不致命）。"""
    return await shared().warm()


async def shutdown() -> None:
    """服务关闭时收摊：把每个 server 的常驻任务停掉，不留孤儿进程。"""
    await shared().aclose()
