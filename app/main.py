"""
app/main.py —— FastAPI 应用总入口（整个后端的门厅）

uvicorn 启动命令里的 "app.main:app" 拆开就是：
    app.main    → 找 app 包下面的 main.py 这个文件
    :app        → 取这个文件里名字叫 app 的那个变量
所以下面那个 app = FastAPI(...) 是必须叫 app 的，改名就启动不了。

这个文件做的事：
    ① 创建应用        ② 启动钩子（把日志装好、预热 MCP / 向量模型）    ③ 跨域设置
    ④ 两个异常网兜    ⑤ 挂业务路由 + 健康检查 + 静态页面
不在这里做的事：数据库连接（infrastructure/database/session.py 管，各端点按需借会话）。
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app.api.v1.router import api_router
from app.api.v1.schemas import HealthOut
from app.core.config import settings
from app.core.exceptions import AppException
from app.core.logging import setup_logging
from app.infrastructure.embedding.text_embedder import warm_up as warm_up_text_embedder
from app.infrastructure.llm.deepseek import close_client
from app.infrastructure.storage.minio import close_client as close_minio_client
from app.infrastructure.vector_store.text_store import close_client as close_vector_store_client
from app.services.planning.shared import io as planning_io

# 这个文件自己的 logger。__name__ 在这会等于 "app.main"
logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════
# ② 启动钩子：服务起来时要干的事，都写在这里
# ══════════════════════════════════════════════════════════════════
def _log_warmup_result(task: asyncio.Task[None]) -> None:
    """后台预热结束后，把结果写进日志（成功 / 失败 / 被取消）。

    为什么必须有人看一眼结果：后台任务抛出的异常不会自己冒到控制台，
    不接住就被静默吞掉 —— 表现为"代码看着加了预热，但日志里什么都没有"。
    """

    if task.cancelled():
        logger.info("向量模型预热被取消（服务正在关闭）")
        return
    exc = task.exception()
    if exc is not None:
        # 预热失败不致命：第一次真用的时候会再试一次（get_model 里还会加载）
        logger.warning("向量模型预热失败，首个使用它的请求会更慢：%s", exc)
    else:
        logger.info("向量模型预热完成，首个请求不用再等加载")


def _log_mcp_warm_result(task: asyncio.Task[list[str]]) -> None:
    """MCP 常驻 server 预热结束后，把结果写进日志。

    这个回调存在的理由和上面那个一样：后台任务的返回值 / 异常没人接手就等于没做。
    这里成功时会打印"哪几个 server 就绪"，失败时只警告不报错 ——
    预热失败不影响服务可用性，第一次真要用的时候 client 自己还会再连一次。
    """

    if task.cancelled():
        logger.info("MCP 常驻预热被取消（服务正在关闭）")
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("MCP 常驻预热失败，首个规划请求会更慢：%s", exc)
    else:
        logger.info("MCP 常驻就绪：%s", task.result())


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """服务启动时执行 yield 之前的部分，关闭时执行 yield 之后的部分。

    为什么日志要在这里装：
        前面所有验证都只是脚本里手动调 setup_logging()，
        只有放进这里，"日志"才真正跟着服务一起活起来。
        服务启动一次装一次；--reload 重启时靠 setup_logging 自己的幂等保护去重。

    为什么用 yield 分成两半：
        yield 之前 = 开始接收请求之前（准备资源）
        yield 之后 = 服务关闭时（收尾）
        这是 FastAPI 现在推荐的方式，替代老写法的 @app.on_event("startup")。
    """
    setup_logging()
    logger.info("Travel Agent API 启动完成（debug=%s）", settings.debug)

    # 后台预热向量模型：实测首次编码 37 秒（读 1.3GB 权重 12 秒 + torch 首次推理预热 25 秒），
    # 不做预热的话，第一个上传日记的用户要干等 37 秒。
    #
    # 为什么不直接 await warm_up_text_embedder()：那样 uvicorn 启动会卡 37 秒，
    # 而且 --reload 每改一个文件都要再卡一次，开发体验很差。
    #
    # create_task + to_thread 的组合含义：
    #   create_task → 立刻返回，不等结果（所以启动不会被卡住）
    #   to_thread   → 把同步的模型加载丢到线程池，别占住事件循环
    warmup_task = asyncio.create_task(asyncio.to_thread(warm_up_text_embedder))
    warmup_task.add_done_callback(_log_warmup_result)
    logger.info("向量模型预热已投到后台，启动不等待它")

    # 后台预热 2 个常驻 MCP server（weather / attraction）。
    #
    # 为什么必须预热、而且必须后台：MCP server 是独立子进程，起一个 2~4 秒；
    # 不预热的话，第一个规划请求要在里面白等这几秒 ×2 次 fetch。
    # 但如果 await 它，uvicorn 又要卡十几秒才 ready，health 检查直接超时。
    # 所以照样是"create_task → 立刻返回，让连接在后台慢慢建好"。
    #
    # 不在这个名单里的 guide_rag（要加载 1.3GB 的 bge）走懒连：
    # 第一次真的用到攻略检索时才连，连上之后空闲 10 分钟自动关。
    mcp_warm_task = asyncio.create_task(planning_io.warm())
    mcp_warm_task.add_done_callback(_log_mcp_warm_result)
    logger.info("MCP 常驻 server 预热已投到后台")

    yield  # ← 服务在这中间一直运行

    # 收尾第一件事：停掉常驻的 MCP server 子进程。
    # 放在最前面，因为它是唯一需要"跨进程打招呼"的资源：先礼后兵地等它们自己退出
    # （见 client 里的 _stop），实在不行才 cancel。漏了这一步，--reload 每重启一次
    # 就多留 3~4 个孤儿 python 进程。
    await planning_io.shutdown()

    # 收尾：把 LLM 客户端的 HTTP 连接池关掉。
    # 不关的话，uvicorn --reload 每重启一次就留下一个没释放的连接池，
    # 本地开发几十次重启后能看到连接数一路涨上去。
    # 注意：客户端是"第一次调用时才创建"的，没调过就不会有客户端，
    # close_client() 内部会判断 _client 是否为 None，所以这里无条件调用是安全的。
    await close_client()

    # 向量库客户端：pymilvus 走的是 gRPC 长连接，不关的话 --reload 每重启一次
    # 就留一条半开的连接在 Milvus 那边，重启几十次能看到 server 端连接数上涨。
    # 它是同步的 close（不是协程），所以不加 await；没连过就什么都没发生，安全。
    close_vector_store_client()

    # 对象存储客户端（照片桶）。同样是同步函数，且"没用过就没事"，
    # 无条件调用是安全的；关掉是为了不留 HTTP 连接池。
    close_minio_client()

    # 预热任务如果还没跑完就关服务，取消掉它 —— 否则事件循环关闭时会报
    # "Task was destroyed but it is pending" 这种吓人的警告。
    # 注意：to_thread 里的线程本身停不下来（线程池不支持强杀），
    # 但进程马上就退出了，让它随进程一起结束。
    if not warmup_task.done():
        warmup_task.cancel()

    # MCP 预热任务同理：服务还没预热完就关了，把它取消掉。
    # 放在 shutdown() 之后取消是有意的 —— 先让 server 任务有序收摊，
    # 再打断预热，否则预热可能正卡在握手中间，收摊时还要多等一轮超时。
    if not mcp_warm_task.done():
        mcp_warm_task.cancel()

    logger.info("Travel Agent API 已关闭")


# ══════════════════════════════════════════════════════════════════
# ① 创建应用：uvicorn 要找的就是这个变量
# ══════════════════════════════════════════════════════════════════
app = FastAPI(
    title="Travel Agent API",
    description="AI 旅行伴侣：智能行程规划 + 旅行游迹记录",
    version="0.1.0",
    lifespan=lifespan,  # 把上面的启动钩子接上
)


# ══════════════════════════════════════════════════════════════════
# ③ 跨域设置：前端页面将来若单独起服务，在 allow_origins 里加它的地址
# ══════════════════════════════════════════════════════════════════
# 浏览器有个安全规矩叫"同源策略"：页面和接口不同源时，默认不许发请求。
# 现在的方案是让本服务自己把 HTML 页面发出去（同源），所以这里不需要放行任何来源。
# 哪天页面改成独立进程（比如 Vite 的 5173），把它的地址加进 allow_origins 即可。
app.add_middleware(
    CORSMiddleware,
    allow_origins=[],  # 同源访问不走跨域检查，这里留空；独立部署时再逐个加
    allow_credentials=True,
    allow_methods=["*"],  # 允许 GET / POST / PUT / DELETE 等
    allow_headers=["*"],  # 允许各种请求头
)


# ══════════════════════════════════════════════════════════════════
# ④ 异常网兜 1：业务异常（AppException 及其 6 个子类）
# ══════════════════════════════════════════════════════════════════
# 装了它，services 层 raise PlanningFailedError(...) 之后，
# 前端收到的就是 docs/api.md 规定的 {"detail":..., "error_code":...}。
# 没装它的话，FastAPI 只会回一个纯文本 "Internal Server Error"，
# 7 个错误码等于白写，前端也没法判断到底是哪类问题。
@app.exception_handler(AppException)
async def handle_app_exception(request: Request, exc: AppException) -> JSONResponse:
    """把业务异常翻译成规范响应。

    request：这一次请求的信息（这里只用来记"哪个接口出错了"）
    exc    ：被接住的那个异常对象，身上带着 detail / error_code / status_code / context
    """
    # %r 会调用异常对象的 __repr__，日志里显示成 <PlanningFailedError ... status=500>
    logger.warning("%s %s -> %r", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=exc.status_code,  # 400 / 404 / 500 / 502 由子类决定，这里不判断
        content=exc.to_body(),  # 变成 {"detail": ..., "error_code": ...}
    )


# ══════════════════════════════════════════════════════════════════
# ④ 异常网兜 2：兜住所有"没预料到"的错误
# ══════════════════════════════════════════════════════════════════
# 网兜 1 只接 AppException 那一族。如果代码里冒出 ZeroDivisionError、
# 数据库突然断开这类"谁都没想到"的错，就掉到这里。
# 注意返回给前端的内容里绝不能塞 traceback —— traceback 只进日志，
# 因为它会暴露服务器路径、SQL 语句、甚至密钥，给前端看是安全隐患。
@app.exception_handler(Exception)
async def handle_unexpected_exception(request: Request, exc: Exception) -> JSONResponse:
    """兜底：任何没被上面接住的错误。"""
    # exception() 会自动把完整堆栈写进日志（这是排查问题的关键信息）
    logger.exception("未预期的错误: %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={
            "detail": "服务器内部错误，请联系管理员",
            "error_code": "INTERNAL_ERROR",
        },
    )


# ══════════════════════════════════════════════════════════════════
# ⑤ 挂载路由：五组业务接口统一挂到 /api/v1 下面
# ══════════════════════════════════════════════════════════════════
# 前缀分工：这里给 "/api/v1"（版本前缀），router.py 里给 "/trips" 这类业务前缀，
# 端点文件里只写最后的 "/ping"。三层拼起来才是完整路径：
#     /api/v1 + /trips + /ping  =  /api/v1/trips/ping
# 五组是 trips / diary / users / maps / uploads（见 app/api/v1/router.py）。
app.include_router(api_router, prefix="/api/v1")


# ══════════════════════════════════════════════════════════════════
# ⑥ 健康检查：确认服务活着的最简单接口
# ══════════════════════════════════════════════════════════════════
@app.get("/health", response_model=HealthOut, tags=["system"], summary="健康检查")
async def health() -> HealthOut:
    """浏览器访问 /health 能返回 ok，就说明服务启动成功了。"""
    logger.debug("健康检查被调用")
    return HealthOut(status="ok")


@app.get("/", include_in_schema=False)
async def root() -> dict[str, str]:
    """访问根路径时给个提示，免得看到 404 以为服务没起来。"""
    return {
        "service": "travel-agent",
        "docs": "/docs",
        "ui": "/ui/layout_preview.html",
    }


# ══════════════════════════════════════════════════════════════════
# ⑦ 前端页面：把 presentation/ 目录当静态资源发出去
# ══════════════════════════════════════════════════════════════════
# 为什么由后端自己发：页面和接口同域，浏览器不发跨域预检，CORS 那一段就不用配。
# 为什么挂在 /ui 而不是 /：根路径留给上面的提示和以后的首页，避免吃掉所有未匹配路径。
_PRESENTATION_DIR = Path(__file__).parent / "presentation"


class _UiStaticFiles(StaticFiles):
    """页面和脚本每次都回源校验（no-cache），别让浏览器自己缓存。

    不加这句时 Starlette 不发 Cache-Control，Chrome 会按 Last-Modified 猜一个缓存期，
    改了页面再刷新可能还拿到旧 HTML —— 旧页面还在请求已经删掉的接口，表现就是"图片全裂"。
    """

    async def get_response(self, path: str, scope) -> Response:
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/ui", _UiStaticFiles(directory=_PRESENTATION_DIR, html=True), name="ui")
