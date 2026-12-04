# 本地开发指南

## 环境要求

- Python 3.11+（本机用 conda 环境 `langgraph311`）
- Docker Desktop

## 快速启动

```bash
# 1. 安装依赖（conda 环境，三组可选依赖见 pyproject.toml）
conda activate langgraph311
pip install -e ".[agent,rag,storage]"

# 2. 配置环境变量
cp .env.example .env
# 编辑 .env，填入 LLM_API_KEY（高德地图需 AMAP_API_KEY）

# 3. 启动基础设施（MySQL + etcd + Milvus + MinIO）
docker compose -f docker/docker-compose.yml up -d

# 4. 数据库迁移（两步，顺序不能反）
python -m alembic -c deploy/alembic/alembic.ini upgrade head   # 行程/游迹 5 张表
python scripts/migrate_users.py    # users 表 + trips/diary_entries 的 user_id 外键 + 密码/昵称/头像列

# 5. 导入攻略种子数据（可选）
python scripts/seed_guides.py

# 6. 启动 API（热重载）
python -m uvicorn app.main:app --reload --port 8010
```

> Alembic 的 5 个 revision 只管行程与游迹那 5 张表，**不含 `users`**：
> 多用户、密码、昵称、头像四轮改动都写在同一支幂等脚本 `scripts/migrate_users.py` 里
> （六步：建表 → 默认用户「我」→ 两张表加 `user_id` 并回填 → `password_hash` →
> `password_changed_at` → `nickname` + `avatar_key`），重复跑不会重复插数据。

浏览器打开 http://localhost:8010/docs 查看 API 文档；
前端页面在 `app/presentation/`，服务内路径 `http://localhost:8010/ui/travel_book.html`。

## .env 配置

完整环境变量见 [config.py](../app/core/config.py) 的 `Settings` 类。核心变量：

```ini
DEBUG=true
LOG_LEVEL=DEBUG

# 登录态 cookie 的签名密钥（不填用代码里的默认值，只够本地用；改了等于所有人被踢下线）
AUTH_SECRET=travel-agent-dev-secret-change-me

# MySQL（3308 是 docker-compose 映射到宿主机的端口，容器内仍是 3306）
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3308
MYSQL_USER=travel
MYSQL_PASSWORD=travel123
MYSQL_DATABASE=travel_agent

# Milvus / MinIO
MILVUS_HOST=127.0.0.1
MILVUS_PORT=19530
MINIO_ENDPOINT=127.0.0.1:9000
MINIO_PUBLIC_ENDPOINT=127.0.0.1:9000
MINIO_ACCESS_KEY=minioadmin
MINIO_SECRET_KEY=minioadmin

# 高德「Web服务」Key（不配也能启动，查景点时才报错）
AMAP_API_KEY=your-amap-web-service-key

# LLM
LLM_PROVIDER=deepseek
LLM_API_KEY=sk-your-deepseek-key
LLM_BASE_URL=https://api.deepseek.com
LLM_MODEL=deepseek-flash
# Embedding (本地运行，首次下载约 1.3GB)
EMBEDDING_MODEL=BAAI/bge-large-zh-v1.5
EMBEDDING_DEVICE=cpu
```

> 为什么三个服务都用 `127.0.0.1` 而不是 `localhost`：Windows 下 `localhost` 会先解析到
> IPv6 的 `::1`，Docker 映射的端口连 `::1` 会卡到超时（详见 `.env.example` 的注释）。

## 项目结构速查

```
app/
├── main.py              # 入口
├── core/                # 配置、日志、类型定义
├── api/                 # FastAPI 路由
├── services/            # 业务 Agent
│   ├── planning/        # 行程规划
│   │   ├── shared/      #   共用底座：io / support / schemas / state / prompts
│   │   ├── plan/        #   生成阶段：nodes.py + graph.py
│   │   └── organize/    #   整理阶段：删/加景点之后只重排被改的那一天
│   │       ├── day.py       #     一天的整理：plan_day 调模型 + accept 校验
│   │       └── jobs.py      #     BackgroundTasks 入口、全局锁、只写这一天的 _write_day
├── infrastructure/      # 外部依赖
│   ├── database/        # MySQL + ORM（含 repositories/）
│   ├── vector_store/    # Milvus
│   ├── embedding/       # 向量化模型
│   ├── llm/             # LLM 客户端
│   ├── mcp/             # MCP Client + 3 个 Server（attraction / weather / guide_rag）
│   └── storage/         # MinIO
└── presentation/        # 前端页面：7 个 HTML + auth.js + china_map.json
```

> `app/services/` 下只有 `planning/`：游迹的写/读/删不需要编排，直接由
> `api/v1/endpoints/diary.py` 调 repository，所以没有 `services/diary/` 这一层。
```

## 代码规范

```bash
ruff format .     # 格式化
ruff check .      # 检查
mypy app/         # 类型检查
```

## 验证方式（离线自检，无 pytest 自动化测试套件）

```bash
# 1. 规划模块自检（离线跑通生成图全链路，不发网络请求）
python -m tests.selfcheck_planning

# 2. 基础设施冒烟（真连 DeepSeek / bge / Milvus / MinIO，跑一次几十秒）
python scripts/check_infra.py

# 3. 接口回归：起服务后按 docs/api.md 的端点逐个探活（健康检查 + 列表 + 删/加景点）
```

## 常见问题

**Docker 启动 Milvus 失败？**
Milvus 需要至少 4GB 内存，检查 Docker 内存分配。

**Embedding 模型下载慢？**
设置 `HF_ENDPOINT=https://hf-mirror.com` 使用 HuggingFace 镜像。
