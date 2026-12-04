"""v1 版本的总路由：把三组端点汇总到一个 api_router 上。

为什么要多这一层，而不是在 main.py 里分别 include 三次？
    1. main.py 只关心"有一坨 /api/v1 的接口"，不关心里面有哪几组
    2. 以后加新模块（比如 auth），只改这里，main.py 一行不用动
    3. 前缀分工清晰：/api/v1 由 main.py 给，/trips 这类业务前缀由这里给

路径最终拼成：main.py 的 "/api/v1" + 这里的 "/trips" + 端点里的 "/ping"
          = /api/v1/trips/ping
"""

from fastapi import APIRouter

from app.api.v1.endpoints import diary, maps, planning, uploads, users

api_router = APIRouter()

# include_router 的三个参数各管一件事：
#   router  → 要挂进来的那组端点
#   prefix  → 这组端点的统一前缀（写在端点上会重复，所以集中在这里给）
#   tags    → 在 /docs 里分组显示的名字
api_router.include_router(planning.router, prefix="/trips", tags=["行程规划"])
api_router.include_router(diary.router, prefix="/diary", tags=["旅行日记"])
api_router.include_router(users.router, prefix="/users", tags=["用户"])
api_router.include_router(maps.router, prefix="/maps", tags=["地图"])
api_router.include_router(uploads.router, prefix="/uploads", tags=["上传"])
