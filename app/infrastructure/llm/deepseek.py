"""app/infrastructure/llm/deepseek.py —— DeepSeek 大模型客户端

== 这个文件干什么 ==

项目里所有"要模型说话"的地方，最终都调这里的两个函数：

    chat()             普通对话，返回一段纯文本
    chat_structured()  返回一个 Pydantic 对象（结构化输出）

比如行程规划第一步 extract_requirements，就是要模型把用户那句
"我想带我爸妈去成都玩三天，预算五千，别太累" 变成 TripRequirements 对象。
那种场景用 chat_structured 最合适：拿到的就是有类型、有校验的对象，
不用自己解析字符串。

== 为什么用 openai 这个 SDK 去调 DeepSeek ==

DeepSeek 提供了"OpenAI 兼容"接口：地址不同，但请求体、响应体格式和 OpenAI 一样。
所以不用为它单独学一套 SDK，直接用 openai 官方库，把 base_url 指过去就行：
    base_url = https://api.deepseek.com     （注意不带 /v1）
    model    = deepseek-flash
好处是将来换成别的兼容服务（比如本地 vLLM），只要改 .env，代码不动。

== 这个文件里的三个关键设计 ==

① 客户端全局只有一个（get_client 里的单例）
   每次请求都新建 AsyncOpenAI 会重复建连接池、重复 TLS 握手，很浪费。
   而且它是异步客户端，内部自带 httpx 连接池，复用才对。

② 重试只在"该重试的错误"上做
   网络抖一下、被限流（429）、上游 5xx → 值得等一秒再来一次。
   401 / 400 这类错误重试一百次也没用（key 错了、参数不合法），必须立刻报。
   所以 _is_retryable 就是这个判断器，重试 3 次，间隔 1s / 2s / 4s。

③ 结构化输出失败时"修一次"
   模型偶尔会把 JSON 包进 ```json 代码围栏，或漏个引号。
   直接抛错太浪费（这次调用已经付过 token 了），所以把错误原话回给它，
   让它自己改一次；还不行才抛 LLMServiceError。

== 出错时抛什么 ==

统一抛 core/exceptions.py 里的 LLMServiceError（502 + 错误码 LLM_ERROR），
上层（services / api）不需要知道 openai 的各种异常类型，
catch 我们的 LLMServiceError 就够了 —— 这就是 exceptions.py 存在的意义。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypeVar, cast

from openai import (
    APIConnectionError,
    APIError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    RateLimitError,
)
from openai.types.chat import ChatCompletion
from pydantic import BaseModel, ValidationError

from app.core.config import settings
from app.core.exceptions import LLMServiceError

logger = logging.getLogger(__name__)

# 结构化输出的目标类型：任何 Pydantic 模型都行
ModelT = TypeVar("ModelT", bound=BaseModel)

# 一条消息就长这样：{"role": "user", "content": "..."}
# role 通常是 system / user / assistant 三种。
# 但开了 tool calling 之后还会出现两种"不是纯文本"的消息：
#   assistant 带 tool_calls（值是列表，不是字符串）
#   role="tool" 带 tool_call_id（多了个必须原样回传的 id）
# 所以这里的值类型必须是 Any —— 写成 dict[str, str] 会直接把这些消息卡在类型层。
Message = dict[str, Any]

# 重试策略：总共试 3 次（第 1 次 + 2 次重试），间隔按 1s / 2s 递增
_MAX_ATTEMPTS = 3
_BACKOFF_SECONDS = (1.0, 2.0)

# 单次请求超时（秒）。DeepSeek 一般 2–10 秒返回，30 秒还没动静基本就是卡住了
_REQUEST_TIMEOUT = 30.0

# ══════════════════════════════════════════════════════════════════
# 客户端单例
# ══════════════════════════════════════════════════════════════════
# 模块级变量，第一次调用时创建，之后一直复用。
# 用 None 表示"还没建"，而不是一开始就建：因为建客户端需要 api_key 非空，
# 把校验推迟到第一次真正调用，错误信息才离使用现场最近。
_client: AsyncOpenAI | None = None


def _ensure_api_key() -> None:
    """没有 key 就别发请求了 —— 直接给出人话错误，比等 401 一圈回来强。"""

    if not settings.llm_api_key.strip():
        raise LLMServiceError(
            "LLM_API_KEY 为空：请先在项目根目录的 .env 里填上 DeepSeek 的 API Key",
            context={"provider": settings.llm_provider, "base_url": settings.llm_base_url},
        )


def get_client() -> AsyncOpenAI:
    """拿到全局唯一的异步客户端（没有就建一个）。"""

    global _client  # 要修改模块级变量，必须声明

    _ensure_api_key()

    if _client is None:
        _client = AsyncOpenAI(
            api_key=settings.llm_api_key,
            # 注意 base_url 不带 /v1：DeepSeek 的地址就是 https://api.deepseek.com
            base_url=settings.llm_base_url,
            timeout=_REQUEST_TIMEOUT,
            # max_retries=0：SDK 自带的重试我们不用，改用自己的 _call_with_retry，
            # 这样重试次数、间隔、日志都在我们自己手里，出问题好排查
            max_retries=0,
        )
        logger.debug(
            "DeepSeek 客户端已创建 base_url=%s model=%s",
            settings.llm_base_url,
            settings.llm_model,
        )

    return _client


async def close_client() -> None:
    """关掉客户端（应用退出时调用，避免留下没关的 HTTP 连接）。"""

    global _client

    if _client is not None:
        await _client.close()
        _client = None
        logger.debug("DeepSeek 客户端已关闭")


# ══════════════════════════════════════════════════════════════════
# 重试：哪些错误值得再试一次
# ══════════════════════════════════════════════════════════════════
def _is_retryable(exc: APIError) -> bool:
    """判断这个"上游错误"再试一次有没有意义。

    只处理 openai 的错误类型；我们自己写错的代码（TypeError 等）不在这里判断，
    那种错误由 _call_with_retry 原样抛出去 —— bug 就该像 bug 一样报出来。
    """

    # 连不上、超时、被限流：换一次说不定就好了
    # （APITimeoutError 是 APIConnectionError 的子类，会被一起匹配到）
    if isinstance(exc, (APIConnectionError, APITimeoutError, RateLimitError)):
        return True
    # 服务端错误（5xx）和限流（429）值得重试；4xx 里的 400/401/403 不值得
    if isinstance(exc, APIStatusError):
        return exc.status_code >= 500 or exc.status_code == 429
    return False


async def _call_with_retry(
    label: str,
    factory: Callable[[], Awaitable[ChatCompletion]],
) -> ChatCompletion:
    """执行 factory()，失败时按策略重试；最终仍失败就抛 LLMServiceError。

    factory 是一个"无参、返回协程"的函数 —— 传函数而不是传协程对象，
    因为协程对象只能 await 一次，重试时必须重新创建。

    这里只捕获 openai 的 APIError 家族：
        上游出问题（网络/限流/5xx）→ 重试，最后包装成 LLMServiceError(502)
        我们自己写错代码（TypeError/KeyError/参数拼错）→ 不捕获，原样抛出
    后一条很重要：如果把编程错误也包装成"上游服务挂了"，线上告警会指向
    完全错误的方向，排查时会被带偏 —— 这是企业开发里最忌讳的"错误归因污染"。
    """

    last_exc: APIError | None = None

    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            return await factory()
        except APIError as exc:
            last_exc = exc
            if attempt >= _MAX_ATTEMPTS or not _is_retryable(exc):
                break
            delay = _BACKOFF_SECONDS[min(attempt - 1, len(_BACKOFF_SECONDS) - 1)]
            logger.warning(
                "%s 第 %d 次失败（%s: %s），%.1f 秒后重试",
                label,
                attempt,
                type(exc).__name__,
                exc,
                delay,
            )
            await asyncio.sleep(delay)

    # 走到这里说明重试用完了或者错误不值得重试。
    # last_exc 为 None 理论上到不了（循环里要么 return 要么赋值），防御性写一下，
    # 顺便让类型检查知道下面 last_exc 一定不是 None。
    if last_exc is None:  # pragma: no cover
        raise LLMServiceError(f"{label} 调用失败：未知原因（没有捕获到上游错误）")

    logger.error("%s 最终失败：%s", label, last_exc)
    raise LLMServiceError(
        f"{label} 调用失败：{type(last_exc).__name__}: {last_exc}",
        context={
            "provider": settings.llm_provider,
            "model": settings.llm_model,
            "attempts": _MAX_ATTEMPTS,
        },
    ) from last_exc


# ══════════════════════════════════════════════════════════════════
# 底层：真正发请求的地方（chat / chat_structured 都走它）
# ══════════════════════════════════════════════════════════════════
async def _create(
    *,
    messages: list[Message],
    model: str,
    temperature: float,
    max_tokens: int | None,
    response_format: dict[str, str] | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | None = None,
) -> ChatCompletion:
    """发一次 chat.completions 请求，返回原始响应对象（不是文本）。"""

    client = get_client()

    # 组装参数。max_tokens 为 None 时不传，交给服务端用默认值
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    if response_format is not None:
        kwargs["response_format"] = response_format
    if tools:
        kwargs["tools"] = tools
        # tool_choice 不传时服务端默认 auto：调不调由模型自己定，这正是我们要的
    if tool_choice is not None:
        kwargs["tool_choice"] = tool_choice

    async def _once() -> ChatCompletion:
        # 用 **kwargs 传参有个副作用：mypy 解不开 SDK 里那一串 @overload，
        # 会把返回值当成 Any。这里显式 cast 一下，把"这个调用确实返回
        # ChatCompletion"这件事告诉类型检查器，而不是让 Any 一路往下漏。
        return cast(ChatCompletion, await client.chat.completions.create(**kwargs))

    started = time.perf_counter()
    completion = await _call_with_retry(f"deepseek.chat({model})", _once)
    elapsed_ms = (time.perf_counter() - started) * 1000

    # 用量统计：prompt + completion = 总 token，排查"为什么这次这么贵"时有用
    usage = getattr(completion, "usage", None)
    if usage is not None:
        logger.debug(
            "模型 %s 耗时 %.0f ms，token: prompt=%s completion=%s total=%s",
            model,
            elapsed_ms,
            usage.prompt_tokens,
            usage.completion_tokens,
            usage.total_tokens,
        )

    # 推理模型会把"思考过程"放在 reasoning_content 里，正文另算。
    # 这里只记录长度，不打印内容：内容可能很长，而且没必要进日志文件。
    reasoning = getattr(completion.choices[0].message, "reasoning_content", None)
    if reasoning:
        logger.debug("本次思考过程 %d 字符（只记长度）", len(reasoning))

    return completion


# ══════════════════════════════════════════════════════════════════
# 对外函数一：普通对话
# ══════════════════════════════════════════════════════════════════
async def chat(
    messages: list[Message],
    *,
    temperature: float = 0.7,
    max_tokens: int | None = None,
    model: str | None = None,
) -> str:
    """普通对话，返回模型说的话（纯文本）。

    参数：
        messages      对话历史，按顺序排：[{"role": "system"...}, {"role": "user"...}]
        temperature   0 最稳、1 最有想象力。抽取信息用 0–0.3，写作/文案用 0.7–1.0
        max_tokens    最多生成多少 token。None = 用服务端默认。
                      ⚠️ deepseek-flash 是"推理模型"：它先在内部写一段思考
                      （reasoning_content），再输出正文。max_tokens 管的是两者之和，
                      所以给到 50 这种小值会看到 finish_reason=length、正文为空。
                      实测：正文 16 字时总计约 109 token（思考占 ~90）。
                      建议日常调用 max_tokens ≥ 200。
        model         临时换模型；None = 用 .env 里的 settings.llm_model
    """

    chosen_model = model or settings.llm_model
    completion = await _create(
        messages=messages,
        model=chosen_model,
        temperature=temperature,
        max_tokens=max_tokens,
    )

    content = (completion.choices[0].message.content or "").strip()

    # 空回复不能当成"模型说了空字符串"往下传 —— 上层拿到空字符串会继续出错，
    # 报错点离真正原因（比如被内容审核拦了）太远。这里就地报，并且区分两种原因：
    finish_reason = completion.choices[0].finish_reason
    if not content:
        if finish_reason == "length":
            raise LLMServiceError(
                "模型思考过程把 max_tokens 用光了，正文没来得及输出。"
                "deepseek-flash 是推理模型，思考也要占 token，请把 max_tokens 调大（建议 ≥200）",
                context={"model": chosen_model, "finish_reason": finish_reason},
            )
        raise LLMServiceError(
            "模型返回了空内容（可能被内容审核拦截）",
            context={"model": chosen_model, "finish_reason": finish_reason},
        )

    return content


# ══════════════════════════════════════════════════════════════════
# 对外函数二：结构化输出
# ══════════════════════════════════════════════════════════════════
def _json_instruction(schema: type[BaseModel]) -> str:
    """把 Pydantic 模型的 JSON Schema 写进提示词里。

    为什么要明说："只输出 JSON" 这条约束模型不一定会遵守。
    把 schema 摆出来 + 用 response_format 打开 JSON 模式，成功率会高很多。
    """

    schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False, indent=2)
    return (
        "你是一个只输出 JSON 的助手。\n"
        "请严格按照下面的 JSON Schema 生成一个 JSON 对象，"
        "字段名、类型必须完全一致。\n"
        "不要输出 Markdown 代码围栏（不要 ```），不要输出任何解释文字。\n\n"
        f"JSON Schema:\n{schema_json}"
    )


async def chat_structured(
    messages: list[Message],
    schema: type[ModelT],
    *,
    temperature: float = 0.0,
    max_tokens: int | None = None,
    model: str | None = None,
) -> ModelT:
    """让模型按 schema 输出，并返回校验过的 Pydantic 对象。

    失败路径：
        ① JSON 语法都不合法  → 把错误告诉模型，让它改一次（repair）
        ② 结构对但校验不过（缺字段、类型不对） → 同样让它改一次
        ③ 修完还不行 → 抛 LLMServiceError，context 里带原始输出片段方便排查
    """

    chosen_model = model or settings.llm_model

    # 把 schema 说明放在最前面当 system 提示。用户自己的 messages 接在后面。
    payload: list[Message] = [
        {"role": "system", "content": _json_instruction(schema)},
        *messages,
    ]

    completion = await _create(
        messages=payload,
        model=chosen_model,
        temperature=temperature,
        max_tokens=max_tokens,
        # JSON 模式：服务端会尽量保证返回的是合法 JSON 对象
        response_format={"type": "json_object"},
    )
    raw = (completion.choices[0].message.content or "").strip()

    parsed, error = _try_parse(raw, schema)
    if parsed is not None:
        return parsed

    # ── 第一次失败：把错误原话回给模型，让它自己修一次 ──
    logger.warning("结构化输出校验失败（%s），尝试让模型修复一次", error)
    repair_messages: list[Message] = [
        *payload,
        {"role": "assistant", "content": raw},
        {
            "role": "user",
            "content": (
                f"你上面的输出不符合要求：{error}\n"
                "请只输出修正后的 JSON 对象，不要解释，不要代码围栏。"
            ),
        },
    ]
    repaired = await _create(
        messages=repair_messages,
        model=chosen_model,
        temperature=temperature,
        max_tokens=max_tokens,
        response_format={"type": "json_object"},
    )
    raw_repaired = (repaired.choices[0].message.content or "").strip()

    parsed, error = _try_parse(raw_repaired, schema)
    if parsed is not None:
        logger.info("结构化输出经一次修复后成功")
        return parsed

    # ── 两次都不行 → 抛错，把原始输出留一段在 context 里 ──
    raise LLMServiceError(
        f"模型输出无法解析成 {schema.__name__}：{error}",
        context={
            "model": chosen_model,
            "schema": schema.__name__,
            "raw_preview": raw[:300],
            "repaired_preview": raw_repaired[:300],
        },
    )


# ══════════════════════════════════════════════════════════════════
# 对外函数三：带工具的一轮（tool calling）
# ══════════════════════════════════════════════════════════════════
#
# 和 chat_structured 的分工：
#   chat_structured  一轮定死 —— 你给 schema，它一次就得出结果，中途不许"停下来问"
#   chat_with_tools  允许模型中途说"我要先查一下"，由调用方执行完再把结果喂回去
#
# 这一层只负责"发一轮 + 把模型的意图翻译成 Python 对象"，不负责循环。
# 循环（最多几步、超时怎么办、要不要强制收口）属于业务层。


@dataclass
class ToolCall:
    """模型要求执行的一次工具调用。"""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class ToolTurn:
    """一轮带工具的回复：要么是"我要调工具"，要么是"这是我的答案"。"""

    content: str | None
    tool_calls: list[ToolCall]
    finish_reason: str
    # 回灌时必须把这一条原样放回 messages（role=assistant），否则下一轮协议校验过不去。
    # 只保留协议要求的三个键 —— reasoning_content 之类不要回传。
    raw_message: dict[str, Any]


async def chat_with_tools(
    messages: list[Message],
    tools: list[dict[str, Any]],
    *,
    temperature: float = 0.0,
    max_tokens: int | None = None,
    model: str | None = None,
    tool_choice: str | None = None,
    json_output: bool = False,
) -> ToolTurn:
    """发一轮带工具清单的请求，返回模型这一轮的想法。

    参数：
        tools        OpenAI 形式的 function 定义列表，长这样：
                     [{"type": "function", "function": {"name": ..., "parameters": {...}}}]
                     具体的 tools 清单由调用方按 MCP 返回的 schema 生成
        tool_choice  "auto"（服务端默认）/ "none" / "required"；None = 不传，按 auto
        json_output  同时打开 JSON 模式。tools 与 response_format=json_object 能否共存
                     要实测才知道 —— 这个开关就是留给那次验证用的

    不重试也不修 JSON：这一层只管"发一轮"，失败了由调用方决定降级还是收口。
    网络/限流/5xx 的重试仍然复用 _create 里那套。
    """

    chosen_model = model or settings.llm_model

    completion = await _create(
        messages=messages,
        model=chosen_model,
        temperature=temperature,
        max_tokens=max_tokens,
        response_format={"type": "json_object"} if json_output else None,
        tools=tools or None,
        tool_choice=tool_choice,
    )

    choice = completion.choices[0]
    message = choice.message

    calls: list[ToolCall] = []
    for raw_call in message.tool_calls or []:
        fn = getattr(raw_call, "function", None)
        if fn is None:  # pragma: no cover —— 服务端不会给这种形状
            continue
        try:
            parsed = json.loads(fn.arguments or "{}")
        except json.JSONDecodeError:
            # 模型把参数写成非法 JSON 时不要直接崩：留空字典，让工具自己报"缺参数"，
            # 这条错误会以 role=tool 回灌给模型，它下一轮能自己改对。
            logger.warning("工具 %s 的参数不是合法 JSON：%s", fn.name, (fn.arguments or "")[:80])
            parsed = {}
        calls.append(
            ToolCall(
                id=raw_call.id,
                name=fn.name,
                arguments=parsed if isinstance(parsed, dict) else {},
            )
        )

    # 手工拼回灌用的 assistant 消息，而不是 message.model_dump()：
    # 后者会把 reasoning_content 一起带进去，回传推理过程有些实现会拒。
    raw_message: dict[str, Any] = {"role": "assistant", "content": message.content}
    if message.tool_calls:
        raw_message["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.function.name, "arguments": call.function.arguments or "{}"},
            }
            for call in message.tool_calls
        ]

    logger.info(
        "tool turn：finish_reason=%s 工具调用 %d 个 正文 %d 字",
        choice.finish_reason,
        len(calls),
        len((message.content or "").strip()),
    )

    return ToolTurn(
        content=(message.content or "").strip() or None,
        tool_calls=calls,
        finish_reason=str(choice.finish_reason or ""),
        raw_message=raw_message,
    )


def _strip_fence(raw: str) -> str:
    """去掉 Markdown 代码围栏，只留里面的 JSON。

    模型很爱把 JSON 包成这种样子：
        ```json
        {"greeting": "hi"}
        ```
    不剥掉的话 json.loads 第一步就失败（第一行是 ``` 而不是 {）。
    这不算模型"错"，它只是习惯性加了围栏，所以我们替它剥掉，
    而不是让它重新调一次 API —— 省一次 token，也省一次往返。
    """

    text = raw.strip()
    if not text.startswith("```"):
        return text

    lines = text.splitlines()
    # 第一行是 ``` / ```json / ```JSON，整行丢掉
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    # 最后一行如果只有 ```，也丢掉
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]

    return "\n".join(lines).strip()


def _try_parse(raw: str, schema: type[ModelT]) -> tuple[ModelT | None, str | None]:
    """尝试把文本变成对象。成功返回 (对象, None)，失败返回 (None, 错误说明)。

    三步都得过：
        ① _strip_fence —— 先剥掉可能的 ``` 围栏
        ② json.loads  —— 是不是合法 JSON 文本
        ③ model_validate —— 字段齐不齐、类型对不对
    任何一步失败都把错误返回给调用方，由它决定要不要让模型修。
    """

    text = _strip_fence(raw)
    if not text:
        return None, "返回内容为空"

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f"不是合法 JSON（{exc}）"

    try:
        return schema.model_validate(data), None
    except ValidationError as exc:
        # 只取前 3 条错误，避免 context 里塞一大段
        brief = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()[:3]
        )
        return None, f"字段不符合 schema（{brief}）"


# ══════════════════════════════════════════════════════════════════
# 自检块：直接运行本文件时执行（python -m app.infrastructure.llm.deepseek）
# 这不是单元测试，只是"能不能通"的快速体检
# ══════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    from pydantic import Field

    from app.core.logging import setup_logging

    setup_logging()

    class Ping(BaseModel):
        """自检用的小模型：让模型返回一句问候和一个 1–5 的评分。"""

        greeting: str = Field(description="一句中文问候语")
        confidence: int = Field(ge=1, le=5, description="你对自己回答的把握，1–5")

    async def _self_check() -> None:
        # max_tokens 给 300：推理模型要先写思考再写正文，50 这种值会让正文出不来
        print("① chat()：", end="")
        reply = await chat(
            [{"role": "user", "content": "用一句话说明你能做什么，20 字以内。"}],
            max_tokens=300,
        )
        print(reply)

        print("② chat_structured()：", end="")
        obj = await chat_structured(
            [{"role": "user", "content": "早上好"}],
            Ping,
            max_tokens=300,
        )
        print(type(obj).__name__, obj)

        await close_client()

    asyncio.run(_self_check())
