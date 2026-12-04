"""统一异常定义。

约定：
1. 业务层（services/）只抛这里的异常，不直接碰 HTTPException。
2. API 层（app/api/）注册一个 exception handler，把它翻译成
   docs/api.md 规定的响应体：{"detail": ..., "error_code": ...}

这样 services 不依赖 fastapi，符合 architecture.md 的单向依赖约定；
同一个错误在 CLI、pytest、前端页面里也能拿到带 error_code 的结构。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


# ══════════════════════════════════════════════════════════════════
# 1. 错误码：与 docs/api.md「错误响应」那张表逐条对应
# ══════════════════════════════════════════════════════════════════
class ErrorCode(StrEnum):
    """StrEnum 的好处：既是枚举（IDE 能提示、不会拼错），又能当普通字符串用
    （可以直接塞进 JSON，不用再写 .value）。"""

    VALIDATION_ERROR = "VALIDATION_ERROR"  # 输入校验失败
    NOT_FOUND = "NOT_FOUND"  # 资源不存在
    LLM_ERROR = "LLM_ERROR"  # LLM 调用失败
    PLANNING_FAILED = "PLANNING_FAILED"  # 规划失败
    # 状态冲突：请求本身没写错，但当前状态不允许这么做。
    # 目前唯一用法是"行程已结束之后又被要求删/加景点"。
    CONFLICT = "CONFLICT"
    # 没登录 / 登录态过期 / 密码不对。
    # 和 VALIDATION_ERROR 分开：前端拿到它知道该"跳登录页"，而不是"改输入"
    UNAUTHORIZED = "UNAUTHORIZED"
    INTERNAL_ERROR = "INTERNAL_ERROR"  # 未知错误


# ══════════════════════════════════════════════════════════════════
# 2. 基类：所有业务异常的共同骨架
# ══════════════════════════════════════════════════════════════════
class AppException(Exception):
    """业务异常基类。

    子类只需要覆盖 error_code / status_code 两个类属性，
    detail 和 context 在 raise 的时候传。

    用法：
        raise PlanningFailedError("第三天太赶，无法生成行程", context={"retry": 3})
    """

    # 默认值是兜底：万一有子类忘了覆盖，也不会抛 AttributeError
    error_code: ErrorCode = ErrorCode.INTERNAL_ERROR
    status_code: int = 500

    def __init__(
        self,
        detail: str = "",
        *,
        context: dict[str, Any] | None = None,
    ) -> None:
        # 传给 Exception 本身，这样 str(e) 和日志里能打印出人话
        super().__init__(detail)
        # detail 为空时退化成类名，避免返回空字符串让前端无从判断
        self.detail = detail or self.__class__.__name__
        # context 存排查用的原始信息（哪个工具、第几轮重试），可选
        self.context = context or {}

    def to_body(self) -> dict[str, Any]:
        """拼成 docs/api.md 规定的响应形状。

        {"detail": "错误描述", "error_code": "PLANNING_FAILED"}
        有 context 时额外带上，方便前端或日志排查。
        """
        body: dict[str, Any] = {
            "detail": self.detail,
            # 用 .value 而不是枚举本身：保证 body 里永远是纯字符串，
            # 换任何 JSON 序列化器都不会有歧义
            "error_code": self.error_code.value,
        }
        if self.context:
            body["context"] = self.context
        return body

    def __repr__(self) -> str:
        # 日志里看到 <PlanningFailedError PLANNING_FAILED status=500> 就知道是哪类问题
        return f"<{self.__class__.__name__} {self.error_code} status={self.status_code}>"


# ══════════════════════════════════════════════════════════════════
# 3. 六个子类：一个错误码一个（INTERNAL_ERROR 没有专属子类，走基类默认值）
#    命名避开 pydantic.ValidationError / FastAPI RequestValidationError，
#    否则在 api 层会撞名，except 捕获到错的类。
# ══════════════════════════════════════════════════════════════════
class InvalidInputError(AppException):
    """用户输入不合法：日期写成 2025-02-30、照片 key 不带 photos/ 前缀、正文与照片都没有。"""

    error_code = ErrorCode.VALIDATION_ERROR
    status_code = 400


class ResourceNotFoundError(AppException):
    """按 ID 找不到行程或日记条目。"""

    error_code = ErrorCode.NOT_FOUND
    status_code = 404


class UnauthorizedError(AppException):
    """没登录、登录态过期、密码不对。

    status 用 401：前端拿到这个码就去弹登录页，而不是让用户"再改改输入"。
    detail 里不写"是名字不存在还是密码错了"——分不清，也不该告诉试探的人。
    """

    error_code = ErrorCode.UNAUTHORIZED
    status_code = 401


class TripLockedError(AppException):
    """行程已结束（end_date 早于今天），不能再删/加景点。

    status 用 409 而不是 400：请求本身是合法的，只是"这版已经归档只读"，
    换个时间点同样的请求也会被拒。前端据此提示"已结束，改不了了"。
    """

    error_code = ErrorCode.CONFLICT
    status_code = 409


class LLMServiceError(AppException):
    """LLM 调用失败：超时、被限流、返回内容无法解析成 Pydantic 模型。

    status 用 502 而不是 500：这不是我们自己的 bug，是上游服务异常。
    """

    error_code = ErrorCode.LLM_ERROR
    status_code = 502


class PlanningFailedError(AppException):
    """规划流程最终失败：反复回炉仍对不上约束（名单对不上候选等）。"""

    error_code = ErrorCode.PLANNING_FAILED
    status_code = 500
