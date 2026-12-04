"""
app/core/config.py —— 全局配置中心

【这个文件干什么】
项目里所有"外部参数"（数据库地址、API Key、模型名……）都在这里定义一次。
其它模块统一这样取：

    from app.core.config import settings
    settings.llm_api_key

【为什么集中在一处】
1. 代码里不出现魔法字符串（不写死 "localhost:3306"），换环境只改 .env
2. .env 已写进 .gitignore，不会把密钥提交到仓库
3. 每个字段都有默认值，本地没配也能启动，不会一上来就崩

【加载规则】
pydantic-settings 会把 .env 里的 KEY 自动映射到"同名小写"的字段：
    LLM_API_KEY=sk-xxx      →  settings.llm_api_key == "sk-xxx"
    MYSQL_PORT=3308         →  settings.mysql_port == 3308

注意：键名和字段名对不上时，它**不会报错**，只会静默用默认值。
所以 .env.example、.env、本文件三处的键名必须严格一致。

【优先级】高 → 低
1. 真实环境变量（PyCharm Run 配置 / 命令行 export 设的）
2. 项目根目录的 .env 文件
3. 本文件里写的默认值
"""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# ---------------------------------------------------------------------------
# 路径常量
# ---------------------------------------------------------------------------
# __file__            = .../travel-agent/app/core/config.py
# .parents[0]         = .../travel-agent/app/core
# .parents[1]         = .../travel-agent/app
# .parents[2]         = .../travel-agent          ← 项目根目录
# 用绝对路径的好处：不管你在哪个目录启动程序，都能找到同一个 .env
BASE_DIR = Path(__file__).resolve().parents[2]
ENV_FILE = BASE_DIR / ".env"


class Settings(BaseSettings):
    """
    全部配置项。字段名 = .env 里的键名（小写）。

    分组顺序和 .env.example 保持一致，方便对照检查。
    """

    # ======================= 一、应用 =======================
    # 调试开关。True 时 FastAPI 会开 --reload、日志打得更详细
    debug: bool = True

    # 日志级别：DEBUG / INFO / WARNING / ERROR，供 app/core/logging.py 读取
    log_level: str = "DEBUG"

    # 登录态 cookie 的签名密钥。改它 = 所有人被踢下线（已发的 cookie 全验不过）。
    # 放 .env 里（键名 AUTH_SECRET）；没有就用这个默认值，本地项目够用。
    # 不要写进代码库的公开仓库——它等于"伪造登录态的钥匙"。
    auth_secret: str = "travel-agent-dev-secret-change-me"

    # ======================= 二、MySQL =======================
    # 结构化数据：trips / day_plans / spots / diary_entries 等
    # 主机名用 127.0.0.1 而不是 localhost：Windows 上 localhost 先解析成 IPv6 的 ::1，
    # Docker 映射的端口连 ::1 会一直卡到超时（实测 5 秒后报 Lost connection）。
    mysql_host: str = "127.0.0.1"
    # 3308 是本项目 Docker 容器映射出来的宿主机端口（容器内部仍是 3306）。
    # 本机 3306 被 MySQL57 服务占着、3307 被另一个项目的 chat-mysql 占着，所以避开这两个。
    mysql_port: int = 3308
    mysql_user: str = "travel"

    # 密码只放 .env，这里给同款默认值只为方便本地起得来，生产必须改
    mysql_password: str = "travel123"

    # 数据库名。键名是 MYSQL_DATABASE（不是 MYSQL_DB），字段名跟着键名走
    mysql_database: str = "travel_agent"

    # ======================= 三、Milvus =======================
    # 向量库（一个 collection：text_collection，攻略 RAG）
    # 默认写 127.0.0.1 而不是 localhost：Windows 上 localhost 先解析 ::1，
    # 和 MySQL / MinIO 一起统一，省得排查连接问题时多一个变量
    milvus_host: str = "127.0.0.1"
    milvus_port: int = 19530

    # ======================= 四、MinIO =======================
    # 对象存储：存照片原图（桶 travel-photos）
    # endpoint 是后端自己访问用的地址。
    # 注意：Windows 上 localhost 会先解析 IPv6(::1)，接 MinIO 会超时，必须用 127.0.0.1
    minio_endpoint: str = "127.0.0.1:9000"
    # MinIO 对外地址（预签名链接里带的主机名，只给诊断脚本用；页面取图走后端转发）。
    # 留空则回退到 minio_endpoint；将来服务换机器部署时只改这一项。
    minio_public_endpoint: str = ""
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"

    # ======================= 五、LLM（文本模型）=======================
    # 用于需求提取、行程生成与后台整理（不负责照片理解——那条链已删）
    llm_provider: str = "deepseek"

    # 三个字段直接对应 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL
    # BASE_URL 用官方 OpenAI 格式地址 https://api.deepseek.com，不带 /v1
    llm_api_key: str = ""
    llm_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-flash"

    # ======================= 六、Embedding（向量化模型）=======================
    # 文本用 bge-large-zh（1024 维）
    # 首次运行会自动下载，约 1.3GB，Windows 上建议先设 HF_ENDPOINT 走镜像
    embedding_model: str = "BAAI/bge-large-zh-v1.5"

    # cpu 或 cuda；没有显卡就保持 cpu
    embedding_device: str = "cpu"

    # ======================= 七、地图 / POI（高德）=======================
    # 景点数据源。attraction server 用它查景点列表、评分、区县、门票均价。
    # 必须是"Web服务"平台的 Key：高德把 Web服务 Key 和 JS API Key 分成两套，
    # 用 JS 的 Key 调 restapi 会返回 INVALID_USER_KEY。
    # 留空不报错，本地不配也能启动；只有真去查景点时由 attraction server 报"没配 key"。
    amap_api_key: str = ""

    # -------------------------------------------------------------------
    # pydantic-settings 自身的配置（不是业务字段）
    # -------------------------------------------------------------------
    model_config = SettingsConfigDict(
        # 用绝对路径指定 .env，保证从任何目录启动都能读到
        env_file=ENV_FILE,
        # .env 是 UTF-8 存的，Windows 默认是 GBK，不写会中文乱码
        env_file_encoding="utf-8",
        # 键名大小写不敏感：LLM_API_KEY 和 llm_api_key 都能命中字段
        case_sensitive=False,
        # .env 里出现本类没定义的键时直接忽略，不报错
        # （便于以后增量加配置，不会因为多写一行就启动失败）
        extra="ignore",
    )


# 模块级单例：整个进程只读一次 .env，其它模块 import settings 即可
settings = Settings()


# ---------------------------------------------------------------------------
# 自检入口：python -m app.core.config
# 打印实际加载到的值（密钥打码），用来确认 .env 到底有没有被读到。
# ---------------------------------------------------------------------------
if __name__ == "__main__":

    def _mask(value: str) -> str:
        """密钥打码：只显示前 4 位和长度，防止截图泄露。"""
        if not value:
            return "<空 —— 没读到，检查 .env 键名>"
        return f"{value[:4]}***（{len(value)} 字符）"

    print("=" * 56)
    print(f"配置文件      : {ENV_FILE}")
    print(f"文件是否存在  : {ENV_FILE.exists()}")
    print("=" * 56)
    print(f"debug            : {settings.debug}")
    print(f"log_level        : {settings.log_level}")
    print(
        f"mysql            : {settings.mysql_user}@{settings.mysql_host}:{settings.mysql_port}/{settings.mysql_database}"
    )
    print(f"milvus           : {settings.milvus_host}:{settings.milvus_port}")
    print(f"minio_endpoint   : {settings.minio_endpoint}")
    print(f"llm_provider     : {settings.llm_provider}")
    print(f"llm_model        : {settings.llm_model}")
    print(f"llm_api_key      : {_mask(settings.llm_api_key)}")
    print(f"embedding_model  : {settings.embedding_model} ({settings.embedding_device})")
    print(f"amap_api_key     : {_mask(settings.amap_api_key)}")
    print("=" * 56)
