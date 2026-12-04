# ══════════════════════════════════════════════════════════════════════
# docker/Dockerfile —— travel-agent 的应用镜像
#
# 这个文件干什么：
#   把 app/ 目录和它的依赖一起打进一个镜像，容器启动时直接跑 uvicorn。
#   和 docker-compose.yml 里那个 mysql 服务不同 —— 那个是"用别人的镜像"，
#   这个是我们"自己造一个镜像"。
#
# 构建（必须在项目根目录执行，构建上下文 = 根目录，不是 docker/）：
#   docker build -f docker/Dockerfile -t travel-agent:dev .
#
# 运行（.env 不进镜像，用 --env-file 在启动时注入）：
#   docker run --rm -p 8000:8000 --env-file .env travel-agent:dev
#
# 三个取舍：
#   ① 基础镜像用 python:3.11-slim，不用 python:3.11
#      完整版约 1GB（带编译器、各种系统库），slim 约 50MB。我们全是纯 Python
#      依赖（aiomysql / uvicorn 都有现成 wheel），不需要在镜像里编译任何东西。
#   ② 容器里没有 conda。本机用 langgraph311 环境，镜像里用系统 python + pip，
#      版本由基础镜像保证是 3.11，和 pyproject 的 requires-python 一致。
#   ③ 默认只装"核心依赖"（Week 1 够跑 API + 数据库）。
#      要 LangGraph / 向量库 / MinIO 时用构建参数带上可选组：
#          docker build -f docker/Dockerfile --build-arg APP_EXTRAS=all -t travel-agent:full .
# ══════════════════════════════════════════════════════════════════════

FROM python:3.11-slim

# 构建参数：空 = 只装核心依赖；可传 agent / rag / media / storage / ui / dev / all
ARG APP_EXTRAS=""

# ── 环境变量 ──
# PYTHONDONTWRITEBYTECODE：不生成 __pycache__，镜像里少一堆垃圾文件
# PYTHONUNBUFFERED：print / 日志立刻刷出去，否则 docker logs 会延迟甚至丢最后几行
# PIP_NO_CACHE_DIR：pip 不在镜像里留下载缓存（能省几十 MB）
# TZ：容器内时区，日志时间戳才对得上北京时间
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# ── 系统依赖：只有 tzdata ──
# slim 镜像把时区库精简掉了，不装的话 /etc/localtime 设置无效、日志时间是 UTC。
# 装完立刻删 apt 缓存，否则这一层白白多出几十 MB。
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime \
    && echo "${TZ}" > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

# ── 装依赖 ──
# 老实说明这里的缓存边界：setuptools 打包需要 app/ 源码一起参与，
# 所以"改了代码就让依赖层失效"这件事躲不掉。本地开发能接受（依赖装一次几十秒）。
# 真要把两者彻底分开，得先在临时目录里造一个只有 __init__.py 的假 app 包装依赖，
# 再把真源码覆盖进去 —— 那种写法对新手不直观，这里不用。
COPY pyproject.toml README.md ./
COPY app ./app
RUN if [ -n "${APP_EXTRAS}" ]; then \
        pip install --no-cache-dir ".[${APP_EXTRAS}]"; \
    else \
        pip install --no-cache-dir .; \
    fi

# ── 运行期目录 ──
# app/core/logging.py 会往 ./logs/travel_agent.log 写，容器里 cwd 就是 /app，
# 所以这个目录必须存在且可写（否则启动时 FileHandler 直接抛异常）。
RUN mkdir -p /app/logs

# ── 用非 root 用户跑 ──
# 容器里的进程不需要 root。万一应用被攻破，攻击者拿到的也只是普通用户权限。
RUN useradd --create-home --uid 1000 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# ── 健康检查 ──
# slim 镜像里没有 curl，用 python 自己发一个请求打 /health（app/main.py 里定义的那个）。
# start-period 给 20 秒：uvicorn 起来 + 第一次连数据库需要时间，太早判定会误报 unhealthy。
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import sys, urllib.request; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status == 200 else 1)"

# ── 启动命令 ──
# 用 exec 形式（JSON 数组）：进程直接是 uvicorn，docker stop 能收到信号正常退出。
# 不要加 --reload：那是本地开发的重载监控，容器里文件不会变，白占一个进程。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
