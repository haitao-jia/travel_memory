# 部署指南

## 架构图

```
┌──────────────┐      ┌──────────────┐
│   Browser    │      │    FastAPI   │
│  HTML 页面    │─────▶│  :8010（本机  │
└──────────────┘      │  python 起） │
                      └──────┬───────┘
                             │
        ┌────────────┬───────┴────────┐
        │            │                │
  ┌─────┴─────┐ ┌────┴─────┐  ┌──────┴──────┐
  │  MySQL    │ │  Milvus  │  │   MinIO     │
  │ 宿主:3308  │ │  :19530  │  │ 9000/9001   │
  └───────────┘ └────┬─────┘  └─────────────┘
                     │
               ┌─────┴─────┐
               │   etcd    │
               │ :2379（仅 │
               │  容器内）  │
               └───────────┘
```

## Docker Compose 一键部署

项目根目录执行：

```bash
docker compose -f docker/docker-compose.yml up -d
```

启动后：
- API 文档: http://localhost:8010/docs（FastAPI 由本机 python 起，不在 compose 里）
- MinIO 控制台: http://localhost:9001 (minioadmin / minioadmin)

## docker-compose.yml 服务清单

| 服务 | 容器名 | 宿主机端口 | 用途 |
|------|--------|-----------|------|
| mysql | travel-mysql | 3308 → 容器 3306 | 结构化数据存储（避开本机已占的 3306/3307） |
| etcd | travel-etcd | 不映射 | Milvus 元数据存储（只走 compose 内部网络） |
| milvus | travel-milvus | 19530 / 9091 | 向量存储（攻略 RAG）；9091 是健康检查 |
| minio | travel-minio | 9000 / 9001 | 文件存储（游迹照片）；9001 是控制台 |

FastAPI 应用（`api`）不在 compose 里：本机开发直接 `python -m uvicorn app.main:app --port 8010`
启动，静态页面经 `/ui/` 路径托管（`app/presentation/`）。

## 首次初始化数据库

容器起来之后、启动 API 之前，按顺序跑两步（新库缺任一步都会 500）：

```bash
python -m alembic -c deploy/alembic/alembic.ini upgrade head   # 行程/游迹 5 张表
python scripts/migrate_users.py    # users 表 + user_id 外键 + 密码/昵称/头像列（幂等）
```

Alembic 里没有 `users` 的 revision（多用户是后加的功能），所以这步不能省。

## 环境变量（生产环境）

生产环境需要通过 `.env` 或 Docker Compose `environment` 覆盖以下变量：

```ini
DEBUG=false
LOG_LEVEL=WARNING

# 登录态 cookie 的签名密钥（不配就用代码里的默认值，等于谁都能伪造登录态）
AUTH_SECRET=<随机长字符串>

# LLM / 高德 API Key（必须配置）
LLM_API_KEY=sk-xxx
AMAP_API_KEY=<高德 Web服务 Key>

# 数据库密码（必须修改默认值）
MYSQL_PASSWORD=<强密码>
MINIO_SECRET_KEY=<强密码>
```

> 端口别漏：`MYSQL_PORT` 要跟着 compose 的映射写 `3308`（不是容器内的 3306），
> `MYSQL_HOST` / `MILVUS_HOST` / `MINIO_ENDPOINT` 用 `127.0.0.1` 而非 `localhost`（Windows 会先走 IPv6）。

## 数据持久化

Docker Compose 配置了以下挂载卷：

```yaml
volumes:
  mysql_data:     # MySQL 数据
  etcd_data:      # Milvus 元数据
  milvus_data:    # Milvus 向量数据
  minio_data:     # MinIO 文件存储
```

**备份建议**：
- MySQL: `docker exec travel-mysql mysqldump -utravel -ptravel123 travel_agent > backup.sql`
- MinIO: `minio_data` 卷里是对象文件，但直接热拷贝可能拿到写一半的文件；稳妥做法是
  用 `mc mirror` 同步到另一个目录/桶，或 `docker stop travel-minio` 后再复制卷
- Milvus: 向量可由 `scripts/seed_guides.py` 重建，不备份也不影响结构化数据

## 资源需求

| 资源 | 最低 | 推荐 |
|------|------|------|
| CPU | 4 核 | 8 核 |
| 内存 | 8GB | 16GB |
| 磁盘 | 20GB | 50GB+ |
| GPU | 不需要 | 有更好（加速 Embedding） |

> Milvus 独立部署需要至少 4GB 内存，如果资源紧张可以改用 Chroma（本项目切换到 Chroma 只需改 vector_store 实现，接口不变）。
