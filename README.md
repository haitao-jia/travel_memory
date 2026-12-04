# AI 旅行伴侣

智能行程规划 + 旅行游迹记录 Agent。

## 是什么

输入"端午带父母去成都 4 天，轻松游"，Agent 自动规划逐日行程：查天气、搜景点、挑点排序、写文案，出草稿后经确认落库。行程生成后，删一个景点或在地图上点选加一个景点都是动作即生效：改动秒级落库，后台再让模型把**被改的那一天**重新排顺、重写当天说明；另有景点打卡。旅途中可写"游迹"（正文 + 照片 + 心情），在旅行档案页按城市浏览、在足迹地图上点亮去过的城市。

当前功能边界：只做景点，不做交通住宿；游迹不做 AI 情感分析 / 游记生成 / 情绪曲线（已确定不再扩展）。

支持同机多档案：各账号只看得到自己的行程与游迹，未登录一律回登录页。登录名注册后不可改，另有昵称（只影响显示）和头像：选图后可拖动、缩放，自己挑取景框里那一块，而不是由程序居中裁。

## 界面预览

**旅行档案**：去过的城市在足迹地图上点亮，底部年份卡可多选，选中后地图与轨迹只走那几年。

![旅行档案](docs/images/home.png)

**行程详情**：按天配色的路线图 + 打卡进度，点景点可以打卡。

![行程详情](docs/images/plan.png)

**游迹**：照片 + 正文 + 心情 + 位置，按城市归档，搜索和翻页走独立接口。

![游迹](docs/images/journal.png)

## 快速体验

```bash
# 1. 启动基础设施（MySQL + Milvus + etcd + MinIO）
docker compose -f docker/docker-compose.yml up -d

# 2. 配置 API Key
cp .env.example .env   # 编辑填入 LLM_API_KEY、AMAP_API_KEY

# 3. 安装依赖（本机用 conda 环境 langgraph311）
conda activate langgraph311
pip install -e ".[agent,rag,storage]"

# 4. 数据库迁移 + 攻略种子数据
python -m alembic -c deploy/alembic/alembic.ini upgrade head   # 行程/游迹 5 张表
python scripts/migrate_users.py    # users 表 + user_id 外键 + 密码/昵称/头像列（幂等）
python scripts/seed_guides.py

# 5. 启动
python -m uvicorn app.main:app --reload --port 8010
```

前端页面在 `app/presentation/`：`login.html`（登录 / 注册 / 认领）、`travel_book.html`（旅行档案 + 足迹地图 + 账号设置）、`city_footprints.html`（城市档案）、`layout_preview.html`（行程生成）、`plan_detail.html`（行程详情）、`journal_edit.html` / `journal_view.html`（游迹），另有 `auth.js`（登录守卫，除 `login.html` 外的 6 个页面都挂它）和 `china_map.json`（足迹底图）。API 文档见 http://localhost:8010/docs。

## 技术栈

Python 3.11+ · FastAPI · LangGraph · MCP · MySQL · Milvus · MinIO · bge-large-zh · 高德地图 API · HTML · Docker

## 文档

| 文档 | 内容 |
|------|------|
| [架构设计](docs/architecture.md) | 分层架构、技术选型、数据流、数据库设计、功能范围 |
| [接口文档](docs/api.md) | 完整 API 请求/响应示例 |
| [本地开发](docs/development.md) | 环境搭建、配置 |
| [部署指南](docs/deployment.md) | Docker Compose 部署 |
