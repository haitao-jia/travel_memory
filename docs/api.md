# 接口文档

Base URL: `http://localhost:8010/api/v1`

> 字段约定：全文所有 `trip_id` 都是数据库自增整数（`trips` 表主键），不是 uuid；
> `entry_id` 同理（`diary_entries` 主键）。日期一律 ISO 格式（`2026-11-20`），
> 时间戳为 `2026-11-15T20:27:53`。
>
> **认人方式（登录态）**：登录成功后服务端种 cookie `sid`，值是
> `用户id.签发时间.密码版本.HMAC签名`（见 `app/core/security.py`），30 天过期，改一个字符就验不过。
> 「密码版本」就是库里的 `password_changed_at`（NULL 记作 0）：改密码时它前进，旧 cookie 的版本
> 对不上就被判过期 —— 所以改密码能踢掉别的设备，改昵称/头像不能。
> **没带 sid / 验不过 / 过期 → 所有要认人的端点返回 401**（`error_code: UNAUTHORIZED`）。
> 页面拿到 401 会跳到 `/ui/login.html`，登录后回原页。
> 下面所有行程 / 游迹的接口都按 `user_id` 过滤：**读写别人的 `trip_id` / `entry_id`
> 一律 404**，不是 403 也不是空列表（不暴露"这个 id 存在"）。



***

## 系统

### GET /health

不在 `/api/v1` 前缀下，就是根路径的 `/health`，用来确认服务活着：

```json
{"status": "ok"}
```

### GET /

根路径给个提示，免得打开 `localhost:8010` 看到 404 以为没起来：

```json
{"service": "travel-agent", "docs": "/docs", "ui": "/ui/layout_preview.html"}
```

前端页面不走 API，直接由 `app.mount("/ui", StaticFiles(...))` 静态发出去，
`/ui/travel_book.html`、`/ui/login.html` 等都是这个前缀下的文件。

***

## 用户

### POST /users/register

body：`{ "name": "阿海", "password": "abc123" }`（名字 1–50 字 trim；密码 6–128 位）。
新名字 = 建一个带密码的档案（`201`）；**同名且还没密码的老档案 = 认领**——给它设上
这段密码，原来的行程和游迹一条不丢（也是「我」第一次设密码的入口）。同名且已有密码
→ `400 这个名字已经注册过了`。成功后 `Set-Cookie: sid=…`（直接就是已登录状态）。

```json
{ "user_id": 3, "name": "阿海", "nickname": null, "avatar_url": null, "has_password": true, "created_at": "2026-11-29T14:02:11" }
```

### POST /users/login

body 同注册。密码对 → `200` + `Set-Cookie: sid`；名字不存在 / 没设密码 / 密码错
一律 `401 名字或密码不对`（不区分，否则等于帮人试探这名字注册过没有）。

### POST /users/logout

`204`，清掉 `sid`。

### GET /users/me

当前登录的人；未登录 `401`。前端拿它当"本页要不要跳登录页"的开关。

```json
{ "user_id": 1, "name": "我", "nickname": "阿涛", "avatar_url": "/api/v1/uploads/file?key=photos/20261122/9f3c.jpg", "has_password": true, "created_at": "2026-11-29T13:47:04" }
```

`name` 是**登录名**（唯一，注册后不可改）；`nickname` 是显示用昵称（可空，空就用登录名）；
`avatar_url` 是头像地址（库里只存 MinIO 对象 key，这里按 key 拼成同域地址），空 = 没设头像。

### PATCH /users/me（改昵称 / 头像 / 密码）

**登录名 `name` 不在这里，也改不了**：它是认人的钥匙，改了等于换档，还得连带作废所有旧登录态。
body 三样都可选，但至少给一个：

```json
{ "nickname": "阿涛", "avatar": "photos/20261129/<uuid>.jpg", "password": "新密码", "current_password": "现在用的密码" }
```

| 情况 | 结果 |
| --- | --- |
| `nickname` 给非空串 | `200`，侧栏等显示处立刻用昵称；行程/游迹一条不动；**旧 cookie 继续有效** |
| `nickname` 给空串 `""` | 清掉昵称，显示回到登录名 |
| `avatar` 给 key（上传接口返回的） | `200`，`avatar_url` 换成新签的链接 |
| `avatar` 给空串 `""` | 清掉头像，回到"名字首字"的圆 |
| 带 `password` 但 `current_password` 不对 / 没给 | `401 当前密码不对` |
| 带 `password` 且验得过 | `200`，库里 `password_changed_at` 记成"现在"，**签发更早的 cookie 全部作废**；这次响应里补发新 `sid`，当前这一页不会被踢下线 |
| 传了 `name` | 字段被忽略；若没同时给别的，`400 得改点什么：昵称、头像、密码至少改一样` |
| 什么都没传 | 同上 `400` |

`avatar` 就是 `POST /uploads/photo` 返回的那个 key（先传图、再 PATCH）。前端不直接拿原图当头像：
选完图先进「选头像区域」裁剪层，用户自己拖动、用滑块缩放挑一块，前端裁成 **320×320 的 JPEG**
再上传。后端不校验尺寸与比例，给什么 key 就存什么，只是前端给的都是方的。

要求"当前密码"，是为了防"别人在你没锁屏的电脑前把密码改掉"。改完密码，别的浏览器 /
旧标签页下一次请求就 `401 密码改过了，请重新登录` —— 靠的是 cookie 里带"密码版本"，
不是比时间戳（同一秒内改密码和登录不会互相误伤）。

> 密码存 scrypt 哈希（`scrypt$N$r$p$盐$哈希`），库里没有明文，任何接口都不返回哈希。
> 忘记密码没有邮件找回：本机跑 `python scripts/reset_password.py <名字> [新密码]`
> （`--list` 看有哪些档案），直接改库并把旧登录态作废。删账号、登录失败限流、
> CSRF token、踢设备是刻意不做的（本地单人项目）。

***

## 行程规划

### POST /trips/

创建旅行计划。

请求：



```
{
  "user_input": "端午带父母去成都4天，轻松游",
  "use_rag": true,
  "destination": "成都",
  "start_date": "2026-06-19T08:00:00",
  "end_date": "2026-06-22T20:00:00",
  "pace": "relaxed",
  "styles": ["历史", "美食"],
  "special_requirements": "节奏轻松一点"
}
```

`user_input` 必填（5–500 字）；`destination` / `start_date` / `end_date` / `pace` / `styles` /
`special_requirements` 是**表单直通**字段，全部可选——前端表单填了就直接用（免一次 LLM 抽取），
缺的字段由 extract_requirements 从原话里猜。多传未定义字段返回 422（`extra="forbid"`）。

`use_rag` 可选，默认 `true`。关掉时不启动 `guide_rag` server（它内含 bge 模型，约 1.4GB 内存），
只影响"攻略参考"，景点和天气照查。

响应：



```
{
  "trip_id": 2,
  "destination": "杭州",
  "start_date": "2026-11-20",
  "end_date": "2026-11-22",
  "pace": "relaxed",
  "styles": [],
  "special_requirements": "节奏轻松一点，行程不宜过于紧凑。",
  "days": [
    {
      "day_number": 1,
      "date": "2026-11-20",
      "note": "抵达日不排紧行程：中午前后到杭州，先放行李，14:00 再出门去西湖……",
      "spots": [
        {
          "name": "西湖",
          "category": "自然风光",
          "duration_minutes": 180,
          "ticket_price": 0.0,
          "rating": 4.9,
          "lat": 30.261,
          "lng": 120.174,
          "sort_order": 0,
          "note": "下午 14:00 前后到即可；环湖不必走全程，走湖滨—断桥一段……",
          "source": "attraction"
        }
      ]
    }
  ],
  "created_at": "2026-11-15T20:27:53"
}
```

> 与最初设计的三处差异（已按实现更新）：
>
> 1. `trip_id` 是数据库自增整数（`trips` 主键），不是 uuid。
> 2. `days[].spots[]` 多出 `lat` / `lng` / `sort_order` / `source`：`sort_order` 是当天内的顺序（从 0 开始），
>    `source` 是数据来源（排查用）；`lat` / `lng` 来自高德 POI（GCJ-02），
>    没坐标的 POI 为 0.0 —— 生成期坐标不来自模型，只取自候选的真实值，所以模型写不出假坐标。
> 3. `created_at` 是数据库写入时间，纳秒位省略，形如 `2026-11-15T20:27:53`。

> 落库：这个接口会把行程写进 `trips` / `day_plans` / `spots` 三张表（同一事务），
> 所以同一条输入连发两次会产生两条行程。

### GET /trips（列出全部行程）

记游迹时挑"属于哪一趟"用的列表，按 `created_at` 倒序，**只给摘要、不展开逐日日程**
（展开几十趟只会让一个下拉框变得很重）。

```json
{"total": 3, "trips": [
  {"trip_id": 7, "destination": "成都", "start_date": "2026-06-19", "end_date": "2026-06-22",
   "confirmed_at": "2026-06-10T09:20:31", "created_at": "2026-06-01T21:03:12"}
]}
```

| 参数 | 说明 |
| --- | --- |
| `limit` | 默认 50，`offset` 默认 0 |
| `total` | **本次返回几条**，不是总条数（表里没有 count 查询） |

要逐日日程就再调 `GET /trips/{trip_id}`。

### GET /trips/{trip\_id}

获取已保存的行程。响应结构同 POST /trips/。

不存在时返回 `404` + `{"detail": "行程 2 不存在", "error_code": "NOT_FOUND"}`。

### DELETE /trips/{trip\_id}

真删一版行程，成功返回 **204**（空 body）。

一次删掉的东西：

| 删什么 | 怎么删 |
| --- | --- |
| 行程本身 | `trips` 一行 |
| 日程、景点 | `ON DELETE CASCADE` 跟着走 |
| 挂在这版上的游迹 | `diary_entries.trip_id` 也是 `CASCADE`，跟着走 |
| 这些游迹的照片 | 删行前先把 key 读出来，删完行再逐个删 MinIO 对象 |

> 顺序不能反：照片 key 是从 `diary_entries` / `diary_photos` 里读的，
> 行先删了就读不到了，桶里会留下一堆孤儿对象。
>
> 不挂行程的历史游迹（`trip_id` 为空）不受影响 —— 删的是"这一版"，不是"这个人的日记"。
>
> 删对象失败只记 warning、不回滚：行没了才是用户看到的"删掉了"，
> 剩下的孤儿对象顶多占点存储（和 `DELETE /diary/entries/{id}` 一个口径）。
>
> 不看 `end_date`：已经归档的旧版本也允许删 —— 归档只挡"改"，不挡"删"。

不存在时返回 `404` + `{"error_code": "NOT_FOUND"}`。

### POST /trips/{trip\_id}/confirm

把行程从"草稿"改成"已确认"。响应结构同 POST /trips/，`confirmed_at` 已填。

请求体为空 `{}`。**幂等**：重复调用不会刷新确认时间，所以前端连点两次也不会
出现"刚刚又确认了一次"。

> 为什么要这一步：`POST /trips/` 跑完其实就已经落库了，用户看不出哪一版是"认下来"的。
> `confirmed_at` 空串 = 草稿，有值 = 已确认。它只是一个标记，**不决定能不能改**：
> 能不能改只看 `end_date` 过没过今天，行程没结束（含已确认、进行中）都还能删/加景点，
> 结束之后那一版才归档只读。
>
> 已结束的行程再调 `DELETE .../spots/...` 或 `POST .../spots`，都会返回
> `409` + `{"error_code": "CONFLICT"}` —— 拦截在后端做，不能只靠前端藏按钮：
> 旧标签页或直接调接口仍能打到，改完库变了页面还是旧的。

### POST /trips/{trip\_id}/checkin

给某一天里的某一站打卡，或取消打卡。响应结构同 POST /trips/，被改的那一站
`spots[i].checked_at` 已填（取消时为空串）。

```json
{"day_number": 1, "sort_order": 0, "checked": true}
```

| 字段 | 说明 |
| --- | --- |
| `day_number` | 第几天，从 1 开始 |
| `sort_order` | 当天第几个，从 0 开始（等于页面上看到的序号减一） |
| `checked` | `true` 打卡（写入当前时间）、`false` 取消（清空这一列）；缺省为 `true` |

定位为什么用 `day_number + sort_order`：响应里不带 `spots.id`，但这两个字段在
`spots` 表上有唯一约束 `uq_spots_day_order`，组合起来能唯一定位一行。

> **它与 confirm 的区别**：`checked_at` 有值**不冻结**任何东西。
> 打卡是"我人已经在路上"，所以本端点既不看 `confirmed_at`、也不看 `end_date`：
> 已确认的、甚至已经结束的行程照样能补打卡。
>
> 打卡只 `UPDATE spots.checked_at` 一列，不走 `save_days` 整份重写 —— 后者会重建所有
> spots 行，打卡时间要靠 `(天号, 景点名)` 比对搬回来（仓库层 `_checked_snapshot` 负责
> 这件事）。后台整理只 UPDATE 被改那一天的 note 和 sort_order，行不删不建，打卡不受影响。

错误：行程不存在 `404`；天号 / 序号越界 `400`；多传字段 `422`（`extra="forbid"`）。



### DELETE /trips/{trip_id}/days/{day_number}/spots/{sort_order}

从某一天里删掉一个景点。**两段式**：先秒级落库（`save_days` 覆盖写，序号重新连续）并
立刻返回；再把「这一天重新排顺 + 重写当天说明」挂到后台（模型只碰被改的那一天）。
响应里的 `organizing_days` 就是后台正在整理的天号。

| 约束 | 说明 |
| --- | --- |
| 结束锁定 | 已结束（`end_date` 早于今天）的行程返回 409（删景点也算改） |
| 不删成空天 | 当天只剩这一个景点时返回 400，拒绝删除 |
| 越界 | 行程不存在 404；天号 / 序号越界 400 |
| 当天 note | 自动去掉被删景点的提及（note 里常写着「从 XX 出发」，不删会误导） |

响应：同 POST /trips/，返回删完后的完整行程；`organizing_days` 非空 = 后台正在整理这一天。

### POST /trips/{trip_id}/spots

在地图上点选一个位置，手动加进某一天。请求体带名字、天号和坐标：

```json
{"day_number": 1, "name": "中国国家博物馆", "lat": 39.9055, "lng": 116.4015}
```

| 约束 | 说明 |
| --- | --- |
| 结束锁定 | 已结束（`end_date` 早于今天）的行程返回 409 |
| 不跨天重复 | 同一个景点已经在别的天时返回 400 |
| 距离 | 离当天其他点最远超过 8 公里只在 notice 里提示，不拦 |
| 点数 | 超过建议的 4 个只在 notice 里提示，不拦 |

和 DELETE 同一条路子：落库立刻返回，后台整理这一天（`organizing_days` 同上）。

***

## 记忆检索（已下线）

原计划的跨模态记忆检索（POST /search/memory）随照片记忆链路一起删除（2026-11-23）。
以后要做时再重新设计端点。

## 地图（日记选位置用）

日记要记"在哪儿"，但高德 Key 是「Web服务」类型的**服务端** Key，直接放到前端会被抄走。
所以搜索和反查都从后端转发一次，Key 只留在 `.env`，响应里也不回显。

两个端点都写成**同步 def**：底下的 `get_json` 是阻塞 httpx（带重试），同步 def 在
FastAPI 里走线程池，不会卡住事件循环。

坐标一律是 **GCJ-02**：与高德瓦片、`spots` 表里的 lat/lng 同一套，前端拿到直接落在
底图上，不需要纠偏（浏览器 `navigator.geolocation` 给的是 WGS-84，前端先转一道再送过来）。

### GET /maps/search

```json
{"query": "沙面岛", "places": [{"name": "沙面岛", "address": "荔湾区", "district": "荔湾区", "lat": 23.10781, "lng": 113.24445}]}
```

| 参数 | 说明 |
| --- | --- |
| `q` | 关键词，1–40 字（必填） |
| `city` | 限定城市，≤20 字；空 = 全国范围。页面传行程的 `destination`，避免同名地点跑偏 |
| `limit` | 最多几条，1–20，默认 8 |

走高德 v5 `place/text`；`city` 非空时额外带 `region` + `city_limit=true`。没有坐标的 POI
会被跳过（选了也落不到图上）。高德返回 `status != 1` 时抛 `AppException`，`detail` 里带
`info` / `infocode`。

### GET /maps/regeo

```json
{"address": "广东省广州市荔湾区沙面街道沙面三街3号", "lat": 23.1066, "lng": 113.2444}
```

| 参数 | 说明 |
| --- | --- |
| `lat` | 纬度（GCJ-02） |
| `lng` | 经度（GCJ-02） |

走高德 v3 `geocode/regeo`，`location` 传的是 `"lng,lat"`（顺序别反）。查不到时高德给
`formatted_address: []`（空数组），这里统一收成空串 —— 前端显示"地图选点"，坐标照样能用。

错误：`.env` 缺 `AMAP_API_KEY` 时两个端点都返回 `INTERNAL_ERROR`，`detail` 写明缺哪个变量。

***

## 上传（日记配图用）

**两个端点都要登录**：没登录一律 `401 请先登录` —— 否则谁都能把桶当免费图床、
或者拿着 key 把图读出来看。

照片不进 MySQL，也不进浏览器 localStorage（那里一共才 5~10MB，两三张原图就爆）。
字节写进 MinIO 私有桶 `travel-photos`，日记条目里只留 **object key**。

桶是私有的：看图只有一个口子 —— `GET /uploads/file?key=…`，后端校验登录和 `photos/`
前缀后把字节转发出来（响应带 `Cache-Control: private, max-age=86400`，浏览器可以缓存一天）。
所以库里永远只存 key，前端拿 key 现拼地址，不存任何会过期的链接。

### POST /uploads/photo

`multipart/form-data`，字段名 `file`。

```json
{"key": "photos/20261122/9f3c1a2b….jpg", "url": "/api/v1/uploads/file?key=photos%2F20261122%2F9f3c1a2b%E2%80%A6.jpg"}
```

| 约束 | 说明 |
| --- | --- |
| 类型 | 只收 `image/jpeg` / `image/png` / `image/webp` |
| 大小 | ≤ 10MB（与 storage 层 `_MAX_BYTES` 一致） |
| 空文件 | 400 |

对象名由后端生成（`photos/YYYYMMDD/<uuid>.<ext>`），**不用**上传时的原始文件名：中文名、同名
覆盖、`../` 路径穿越都不可控。前端会先把长边压到 1600px（JPEG 0.82）再传，省时间也省桶。

### GET /uploads/file?key=…

把桶里的字节转发出来（`image/*`，一天私有缓存）。只认 `photos/` 开头的 key，
别的一律 400 `VALIDATION_ERROR`；没登录 401。

前端所有页面都靠 `common.js` 里的 `photoSrc(key)` 拼这个地址，不再有"换链接"的端点，
也不再有会过期的签名地址。

***

## 日记（游迹）

一条「游迹」= 一条动态：正文 + 若干照片，落在 `diary_entries`（照片挂 `diary_photos`），
不再是浏览器里的 localStorage 草稿。照片只存 **key**，看的时候由前端拼 `/uploads/file` 地址。

三件位置信息：`location_city`（城市）、`location_name`（具体地点名，如「沙面岛」）、
`location_lat` / `location_lng`（GCJ-02 坐标，可空）。

### POST /diary/entries（不挂行程的游迹）

补记以前的旅行、或跟行程无关的随手记，落库时 `trip_id` 为空。
请求体与校验同 `POST /diary/{trip_id}/entries`（只是不需要行程存在）。
仍然进档案页游迹流，按日期倒序、可按城市筛选。

### POST /diary/{trip_id}/entries

```json
{
  "timestamp": "2026-11-22T15:06",
  "content_text": "沙面岛好美啊，骑楼的影子一直拉到江边。",
  "mood_score": 5,
  "location_city": "广州",
  "location_name": "沙面岛",
  "location_lat": 23.107,
  "location_lng": 113.244,
  "photos": [{"key": "photos/20261122/9f3c1a2b….jpg"}]
}
```

| 约束 | 说明 |
| --- | --- |
| 内容 | `content_text` 与 `photos` 至少要有一项，否则 400 |
| 心情 | `mood_score` 1–5，可空（不评分） |
| 照片 | 最多 9 张；`key` 必须以 `photos/` 开头 |
| 行程 | `trip_id` 不存在 → 404 |
| 时间 | ISO 字符串，只给日期时按当天 0 点 |

返回 201 + 整条日记（形状同下面的 `DiaryEntryOut`）。`entry_type`（`photo` / `note`）
是读出时按"有没有照片"现算的，库里没有这一列。

### GET /diary/{trip_id}/entries?limit=&offset=

```json
{"trip_id": 26, "total": 2, "entries": [ … ]}
```

按 `timestamp` **从早到晚**（时间轴的顺序）。要"最新在最上面"由前端自行反转。
`limit` 1–200，默认 100。

### GET /diary/entries?limit=

跨行程的游迹流，**最新在最前**（档案页左侧那一栏和下面的统计都读它）。

```json
{"entries": [ … ]}
```

`limit` 1–300、默认 4。档案页的统计要一次拿全量，所以上限放到 300；
没有 `total`：条数就是 `entries.length`，少一次 `COUNT(*)。

### GET /diary/entries/{entry_id}

单条。不存在 → 404（前端查看页据此显示"这一条不在了"）。

### PATCH /diary/entries/{entry_id}

改一条游迹。**局部更新**：只带要改的字段，没带的保持原样（靠 `exclude_unset` 区分
"没传"和"显式传 null"）。别人的游迹同样是 404。

```json
{"mood_score": 4, "content_text": "补一句：傍晚的江风很舒服"}
```

| 字段 | 说明 |
| --- | --- |
| `timestamp` | ISO 字符串，只给日期按当天 0 点 |
| `content_text` | 正文，≤2000 字 |
| `mood_score` | 1–5；显式 `null` = 清掉评分 |
| `location_city` / `location_name` | 城市 / 具体地点名；改了城市又没给坐标时，自动补该城市中心点，不把旧城市坐标留着 |
| `photos` | **整组替换**：传了就按这份重排，`[]` = 照片全删；每个 `key` 必须以 `photos/` 开头 |

响应是改完后的整条（同 `DiaryEntryOut`）。这次没再用到的旧照片对象会顺手从 MinIO 删掉，
删对象失败不影响更新（只记 warning）。

### DELETE /diary/entries/{entry_id}

**真删**：先删 `diary_entries` 那一行（`diary_photos` 由外键 CASCADE 跟着走），
再把这条引用的照片对象从 MinIO 删掉 —— 不留"库里没记录、桶里还躺着"的孤儿。

```json
{"entry_id": 7, "deleted": true, "photos_deleted": 3}
```

照片对象删除失败不回滚行删除（只记 warning）：行的消失才是用户看到的"删掉了"。

***

## 错误响应

所有接口出错时返回：



```
{
  "detail": "错误描述",
  "error_code": "PLANNING_FAILED"
}
```

错误码：



| 码                  | 含义         |
| ------------------ | ---------- |
| `VALIDATION_ERROR` | 输入校验失败     |
| `NOT_FOUND`        | 资源不存在      |
| `UNAUTHORIZED`     | 没登录 / 登录态过期 / 密码不对（401，前端据此跳登录页） |
| `CONFLICT`         | 状态冲突：行程已结束，不能再删/加景点 |
| `LLM_ERROR`        | LLM 调用失败   |
| `PLANNING_FAILED`  | 规划失败       |
| `INTERNAL_ERROR`   | 未知错误       |