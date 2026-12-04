# 架构设计

## 系统分层

```
┌──────────────────────────────────────────┐
│            presentation/                 │
│            7 个静态 HTML 页面             │  ← login / travel_book / city_footprints /
│            + auth.js                     │    layout_preview / plan_detail /
│                                          │    journal_edit / journal_view
└────────────────┬─────────────────────────┘
                 │ fetch /api/v1/...
┌────────────────┴─────────────────────────┐
│            api/                          │
│            FastAPI endpoints             │  ← 请求校验 + 路由 + 响应格式化
│            planning / diary / maps /     │
│            users / uploads               │
└────────────────┬─────────────────────────┘
                 │
┌────────────────┴─────────────────────────┐
│            services/                     │
│            planning/（行程规划 Agent）     │  ← 核心业务逻辑（LangGraph 生成图 + 后台整理）
└────────────────┬─────────────────────────┘
                 │
┌────────────────┴─────────────────────────┐
│            infrastructure/               │  ← 所有外部依赖
│  database │ vector_store │ embedding     │
│  llm │ mcp │ storage                     │
└───────────────────────────────────────────┘
```

依赖方向：**上层依赖下层，同层不互调，infrastructure 是底座。**

| 层 | 职责 | 可依赖 |
|---|------|--------|
| presentation | UI 展示 | api（通过 HTTP 调 FastAPI） |
| api | 请求校验、路由、响应格式化 | services |
| services | 业务逻辑、Agent 编排 | infrastructure（函数入参注入） |
| infrastructure | 外部系统封装 | 无下层，只依赖标准库 |

游迹（日记）没有独立的服务层：写/读/删就是 endpoint 直连 repository，不需要编排，
所以 `app/services/` 下只有 `planning/`，游迹逻辑都在 `api/v1/endpoints/diary.py`。

---

## 技术选型理由

### Agent 编排：一张图 + 一次后台整理

规划模块只有一个 LangGraph 图，改行程不做成图，而是一次带校验的结构化调用：

- **生成图** `plan/graph.py`：5 个业务节点一条直线，一次调用跑完（图内没有中断点，
  所以也不挂 checkpointer）。`plan()` 直接返回最终行程，不需要"放行"。
- **改行程** 没有图：用户的动作（删一个景点 / 地图上点一个位置）本身就是意图，
  不需要模型分诊。端点落库后挂一个后台任务（`organize/`），模型只负责一件事 ——
  把**被改的那一天**重排顺序、重写当天说明，用一个结构化输出（order + note）回来，
  代码校验名字与数量再写库。
- 为什么不做成工具循环：改行程的输入已经是确定动作，模型没有"选工具"的空间；
  一次结构化调用 + 严格校验比三轮工具循环更短、更可预测。

### MCP 协议

- 3 个 MCP Server，各自封装一个数据源：attraction（高德景点）、weather（天气）、
  guide_rag（攻略检索）。
- 核心价值：工具标准化接入，Server 可独立部署/复用。
- MCP Client 支持并行调用（asyncio.gather）；工具清单由 `shared/io.py` 统一封装，
  各阶段只按名字取数据（景点候选 / 天气 / 攻略）。

### 向量库

| 库 | 用途 | Embedding 模型 |
|----|------|----------------|
| `text_store` (Milvus) | 攻略 RAG（enrich_spots 按景点名查介绍） | bge-large-zh |

（原 `clip_store` 图片向量库已随照片记忆链路删除）

### 为什么不用 DDD 全套

- 项目规模不适合领域层 + ORM 层双维护
- 直接用 SQLAlchemy ORM 作为唯一数据模型
- 保留了分层架构，面试可讲"为什么这个规模不引入 DDD"

---

## 数据流

### 行程生成（POST /trips/）

```
表单 preset + 用户原话
  │
  ├─ extract_requirements   → 表单直通（缺必填项报 400）；没填齐的字段从原话猜（P1）
  ├─ gather_info (并行)     → MCP: 天气 + 景点（多页并行，同名去重后按评分截断）
  ├─ route_plan             → LLM 从候选里挑点（风格优先）+ 地理分组 + 每天 ≤4；名单对不上候选就带着问题反馈重试一次，再不过报错（不代码代排）
  ├─ enrich_spots           → Milvus: 按排好的景点名逐条查攻略细节
  ├─ generate_plan          → LLM 只写文案（每天 note / 每点 note / summary）；景点、顺序、坐标、时长全由代码从 P3 结果合成
  └─ 图结束                → plan() 返回最终行程；端点落库（trips / day_plans / spots）
```

### 改行程（DELETE .../spots/{i} 与 POST /trips/{id}/spots）

动作分两段：**先落库并提交，再挂后台整理**（用户不用等模型那十几秒）。

```
① 动作进来（删某个景点 / 地图上点一个位置）
   ├─ 校验：不删成空天 / 不跨天重复 / 已结束 409 / 每张天卡自己选天
   ├─ save_days 覆盖写 + db.commit()   ← 必须显式提交：后台任务比依赖清理的 commit 还早跑
   └─ 立刻返回 TripOut（organizing_days = [被改的那一天]）

② 后台 organize_in_background(trip_id, day, event)
   ├─ 全局锁串行：两天同时整理时，各自读的才是最新一版；同一天连点两下 → again 合并成一轮
   ├─ 读库 → 只取被改的那一天 → plan_day()
   │    chat_structured 出 {order: [景点名...], note: "..."}
   │    accept 校验：名字对回真实景点 / 数量一致 / 不重复 / note 非空，任一不过整条丢弃
   ├─ 只写这一天：UPDATE day_plans.note + 重排 spots.sort_order
   │    行不删不建 → 打卡记录天然留在原行；唯一约束先挪到负数区再写回 0..n-1
   └─ 模型没给成 → 兜底：删除用 _note_without 剔句，新增补一句"另新增了一站"
```

前端不猜、不算：拿到 `organizing_days` 就显示「正在整理第 N 天…」，轮询 `GET /trips/{id}`
直到它空了，再整页换成最新一版。

> 为什么不用整趟覆盖式的 `save_days` 写这一天：那是一条 `DELETE FROM day_plans WHERE trip_id=`
> 全表删，锁面覆盖整趟行程，用户同时在改另一天必撞（实测直接 1205 锁等待超时）。

### 游迹（POST/GET/DELETE /diary/entries）

```
提交游迹（正文 + 照片 key + 心情 + 位置）
  ├─ 校验：正文与照片至少一项；照片 key 必须 photos/ 开头（先经 /uploads/photo 上传）
  ├─ MySQL: diary_entries + diary_photos（只存 object key）
  └─ 档案页读流：GET /diary/entries 按城市/行程筛选翻页；足迹地图按 location_city 点亮
```

照片的理解（Qwen-VL 描述 / CLIP 向量化）与 AI 游记、情绪曲线、高光识别均**未实现**，
且已确定不再添加（2026-11-23）。

### planning 内部结构

两个阶段共用一个底座：

| 目录 | 内容 | 谁依赖 |
|---|---|---|
| `shared/` | `io`（LLM/MCP 的 IO 适配，structured/fetch/warm/shutdown）、`support`（几何计算与数据转换）、`schemas`（LLM 输出契约）、`state`（PlannerState）、`prompts`（生成 P3/P4 提示词） | 生成、整理都依赖 |
| `plan/` | `nodes.py` 五个业务节点；`graph.py` 图的装配 + `plan()` | 生成阶段 |
| `organize/` | `day.py`：一天的整理（`plan_day` 调模型、`accept` 校验 order/note 并对回真实景点名）；`jobs.py`：后台任务入口、全局锁、`again` 合并、只写这一天的 `_write_day`、撞锁重试、模型没给成时的兜底 note | 改行程（删/加景点） |
| `tests/selfcheck_planning.py` | 跨阶段自检入口（假 LLM + 假 MCP 跑通生成图） | — |

依赖方向只有一条：`plan/`、`organize/` → `shared/`；`shared/` 不反向依赖任何一个阶段。

---

## 数据库设计

### MySQL（与 models.py 一致）

```
users
  id, name(唯一, 50), nickname(可空, 50), avatar_key(可空, 200),
  password_hash(可空), password_changed_at(可空, INT 秒), created_at
  -- name 是登录名：注册后不可改（认人的钥匙）；nickname 只影响显示，可空（空=用 name）
  -- avatar_key 是 MinIO 私有桶里的头像对象 key，由 /users/me 按 key 拼同域地址，库里不存 url
  -- 头像的"选哪块"在前端解决：设置弹层里选图 → 裁剪层拖动/缩放 → 裁成 320×320 JPEG 再走
     /uploads/photo 上传，后端只认 key、不校验尺寸（见 docs/api.md 的 PATCH /users/me）
  -- 有密码才能登录；password_hash 为空的老档案（比如存量数据的「我」）先在
     注册页"认领"一次设上密码，认领只补密码，数据不动
  -- 登录态是签名 cookie `sid`（`id.签发时间.密码版本.HMAC`，30 天）；没登录 / 验不过 /
     版本与 password_changed_at 对不上，一律 401

trips
  id, user_id(FK users, NOT NULL, 索引), destination, start_date, end_date, pace,
  confirmed_at(可空，有值=定稿), styles(JSON), companions(JSON),
  weather(JSON), special_requirements, created_at

day_plans
  id, trip_id(FK), day_number, date, note

spots
  id, day_plan_id(FK), name, category, duration_minutes,
  ticket_price, rating, lat, lng, sort_order, note, checked_at(可空)

diary_entries
  id, user_id(FK users, NOT NULL, 索引),
  trip_id(FK, 可空——不挂行程的游迹), timestamp, content_text, mood_score(1-5, 可空),
  tags(JSON), location_city, location_name, location_lat(可空), location_lng(可空), created_at
  -- 没有 entry_type 列：类型(photo|note)由 photos 是否为空在读出时推导
  -- 自己也记 user_id：历史游迹 trip_id 为空，且行程被删游迹跟着没，靠 trip 查不出主人

diary_photos
  id, entry_id(FK), photo_url(MinIO object key), description(恒空),
  aesthetics_score(可空，恒空——照片理解功能未做)
```

> 多用户是"同机多档案 + 真登录"，不是账号平台：所有读写按 `user_id` 过滤，
> 越权返回 404；未登录 401。存量数据（2026-11-29 之前）已全部回填给默认用户「我」
> （`scripts/migrate_users.py`，幂等，可重复跑）。
>
> 登录态是 `app/core/security.py` 里签名的 cookie（HMAC-SHA256，密钥
> `settings.auth_secret`，30 天）。它挡的是"别串档 / 别乱进"，不是工业级鉴权：
> 没有失败次数限制、没有找回密码，本地单机项目刻意不做。

> 建表分工：Alembic 的 revision 只管行程/游迹那 5 张表（`trips` / `day_plans` / `spots` /
> `diary_entries` / `diary_photos`）；`users` 与 `user_id` 外键、密码、昵称、头像列全在
> `scripts/migrate_users.py` 一支幂等脚本里（六步，见 docs/development.md），新库要先 upgrade
> 再跑它。

（companions / tags / description / aesthetics_score 是历史留列，当前没有写入路径；
headcount、accommodation_level、entry_type、diary_voices 等列已由迁移 drop。）

### Milvus

```
text_collection (攻略 RAG)
  id, text, embedding(1024d), metadata(JSON)
```

---

## 项目范围

已交付的模块：

| 模块 | 能力 |
|------|------|
| 基础设施 | FastAPI 分层骨架 + MySQL / Milvus / MinIO / etcd 四个容器，一套 compose 起停 |
| MCP 工具链 | 三个可独立进程运行的 server：景点搜索（高德）、天气（高德）、攻略检索（Milvus 向量库） |
| 行程规划 | LangGraph 五节点流水线：需求抽取 → 天气/景点并行收集 → 选点排序 → 补攻略 → 生成文案。改行程走"动作先落库，后台只重排被改的那一天" |
| 游迹 | 正文 / 照片 / 心情 / 位置四要素的增删改查，按城市归档，足迹地图点亮，轨迹按"第一次到访"播放 |
| 前端 | 7 个页面：登录、旅行档案、城市档案、行程生成、行程详情、游迹编辑、游迹查看 |

明确不做的部分（保持项目聚焦，而不是没写完）：

- **交通与住宿**：只做景点规划，不做订票、订房
- **照片理解与 AI 游记**：不做图片打标、情感分析、情绪曲线、自动成文
- **导出**：不做 PDF / H5 / ZIP 导出
- **跨模态照片检索**：早期做过原型，后整条移除，只保留文本攻略检索
