"""
app/core/logging.py —— 全项目日志的「总开关面板」

== 这个文件到底干什么（先看这里）==

它不记录任何日志内容，只负责在程序启动时，把日志的三条规矩一次性定好：

    规矩 1：每行长什么样   → 见下面的 LOG_FORMAT
    规矩 2：写到哪儿去     → 屏幕 + logs/travel_agent.log 两个出口
    规矩 3：写多细         → 读 .env 里的 LOG_LEVEL

打个比方：项目里有几十个文件，每个都要"报个信"（记录发生了什么）。
如果每个文件自己决定格式、写到哪、写多细，结果就会五花八门、出了问题不知道看哪。
所以在这里统一装一次"总开关面板"，全项目都按它来。

== 谁会用这个文件 ==

只有 main.py 用一次：setup_logging()。其他文件不要 import 这个文件，
它们写到 logging.getLogger(__name__) 就能打日志（因为管道已经借好了）。

== 一个常见误区 ==

真正的日志内容不在这个文件里。像 logger.info("行程生成完成") 这种话，
是业务文件（agent.py / trips.py）自己写的。这里只管规矩，不管内容。
"""

import logging
from pathlib import Path

from app.core.config import settings

# ==== 一、先算清楚日志文件要放在哪 ====
# __file__ 是"当前这个文件的路径"。.parent 是"上一级目录"，连点三次就是往上走三级：
#   Path(__file__)                → ...\travel-agent\app\core\logging.py
#   .parent                       → ...\travel-agent\app\core
#   .parent.parent                → ...\travel-agent\app
#   .parent.parent.parent         → ...\travel-agent          ← 项目根目录
# 为什么要费劲算，不直接写 "logs/travel_agent.log"？
#   因为相对路径取决于"你从哪个目录启动程序"：从 app\ 里启动就跑到 app\logs\，
#   从根启动才在根。用 __file__ 算出来的是绝对路径，从哪启动都指向同一个位置。
# .resolve() 的作用是把路径里可能存在的".."之类整理成真实的绝对路径。
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
LOG_DIR = PROJECT_ROOT / "logs"
LOG_FILE = LOG_DIR / "travel_agent.log"

# ==== 二、规定每行日志长什么样 ====
# 下面这串里的 %(xxx)s 是 logging 自带的"填空位"，会被自动替换：
#   %(asctime)s   → 时间，格式由 TIME_FORMAT 决定，例如 13:55:10
#   %(levelname)s → 级别名，例如 INFO / DEBUG / ERROR
#   %(name)s      → 谁打的，也就是 logger 的名字，例如 app.services.planning.agent
#   %(message)s   → 你真正写的那句话，例如 行程生成完成
# 中间那些 | 只是竖线分隔符，纯装饰。
# 名字后面的 -7s / -20s 有两层意思：
#   s     = 按字符串处理
#   -7    = 左对齐，至少占 7 个字符宽
# 作用是对齐：DEBUG 只有 5 个字、CRITICAL 有 8 个字，不固定宽度的话竖线就会歪。
LOG_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)-20s | %(message)s"
# 只控制 %(asctime)s 那一段，把它从默认的 "2025-06-02 13:55:10,123" 缩短成 "13:55:10"
TIME_FORMAT = "%H:%M:%S"

# ==== 三、把 .env 里写的词翻译成 logging 认识的数字 ====
# 为什么需要这张表：.env 里写的是手打字符串，而 logging 判断"够不够详细"用的是数字。
# 数字越小越啰嗦，设定某个数字后，比它小的日志会被丢弃、比它大的才会打印出来。
# 那张表本身：
#   "DEBUG"    → 10  最细：变量值、每一步的中间结果
#   "INFO"     → 20  正事办成了
#   "WARNING"  → 30  有点不对劲但还能继续
#   "ERROR"    → 40  这次失败了，服务还活着
#   "CRITICAL" → 50  服务本身起不来
# 为什么不直接把字符串丢给 setLevel？因为实测发现：setLevel("DEBUG") 可以，
# 但 setLevel("debug")（小写）会直接抛 ValueError 把服务搞挂，拼错一个字母也一样。
# 所以这里统一走"查表 + 转大写 + 查不到就用默认值"三重保险。
# （dict[str, int] 只是类型标注，告诉读代码的人"键是字符串、值是整数"，不影响运行。）
LEVEL_MAP: dict[str, int] = {
    "DEBUG": logging.DEBUG,  # 10
    "INFO": logging.INFO,  # 20
    "WARNING": logging.WARNING,  # 30
    "ERROR": logging.ERROR,  # 40
    "CRITICAL": logging.CRITICAL,  # 50
}


def setup_logging(level: int | None = None) -> None:
    """把日志这套设施"装好"——装一次，全项目生效。

    名字拆开看：setup = 安装/设置，logging = 日志。
    它是个"动作"，不是数据：跑完就把三件事办完了，自己不记录任何日志。

    参数 level: int | None = None 怎么读：
        level         参数名叫 level，也就是"要把详细程度设成多少"
        : int | None  它可以是整数，也可以是 None（意思是"没指定"）
        = None        默认值。调用时不传，它就是 None
        于是有了两种用法：
            setup_logging()                     不传 → 自动去读 .env 的 LOG_LEVEL
            setup_logging(level=logging.WARNING) 传了 → 就用传进来的（测试用）

    -> None 表示这个函数不返回任何东西（它只负责装好，不负责给结果）。

    重要：这个函数可以安全地重复调用，出口永远只有 2 个，不会越装越多。
    """

    # ── 第一步：拿到「总开关」────────────────────────────────────────────
    # getLogger() 括号里什么都不写 = 拿到 root（总开关）。
    # 整个项目只有这一个 root，所有文件的日志最终都汇总到它这里。
    # 对比一下：getLogger("app.services.planning") 拿到的是"某个文件自己的分开关"。
    root = logging.getLogger()

    # ── 第二步：先看一眼是不是已经装过了（避免重复）──────────────────────
    # root.handlers 是一个「列表」，里面装着已经装好的出口：
    #     还没装过 → []                      空列表
    #     装过一次 → [屏幕出口, 文件出口]     2 个
    # Python 里判断列表很简单：空列表算「假」，有内容算「真」。
    # 所以 if root.handlers: 翻译成人话就是：
    #     「墙上是不是已经装好插座了？」
    #
    # 为什么非要有这一句：装出口这个动作是「追加」，不是「替换」。
    # 再装一遍不是把旧的换掉，而是又挂 2 个上去变成 4 个，后果是
    # 每条日志在屏幕上打印两遍、在文件里写两遍，看起来像程序跑了两轮。
    # 什么时候真的会调第二次：uvicorn --reload 改代码后热重启、
    # PyCharm 里反复点运行、Jupyter 里同一个格子跑两遍 —— 都会。
    if root.handlers:
        # return 单独一句 = 立刻结束这个函数，下面的代码全部不再执行。
        # 放在这里的意思：已经装过了，那就不装了，直接收工。
        return

    # ── 第三步：决定「写多细」──────────────────────────────────────────
    # 调用时没传 level（是 None），就去 .env 里找 LOG_LEVEL 是多少。
    # 调用时传了（比如测试里指定 WARNING），就尊重传进来的值，不去读配置。
    if level is None:
        # settings.log_level 是 .env 里的原文，形如 "DEBUG"（是文字，不是数字 10）
        # settings.log_level.upper()
        #     → 把 "debug" / "Debug" 统一变成 "DEBUG"，防止小写查不到表
        # LEVEL_MAP.get(键, 兜底值)
        #     → 在表里查 "DEBUG" 得到 10；
        #       如果值拼错了（比如写成 "DEUBG"）查不到，就用兜底值 INFO(20)，不报错
        level = LEVEL_MAP.get(settings.log_level.upper(), logging.INFO)

    # 把算出来的数字设给总开关。这就是"设音量"：
    #   设 10 → 10 及以上的全放行（最啰嗦，能看到所有细节）
    #   设 20 → 10 那些 DEBUG 细节被丢弃，20 及以上的照常打印
    #   设 30 → 只有警告及以上才有输出
    root.setLevel(level)

    # ── 第四步：造一个「排版规则」──────────────────────────────────────
    # 注意：formatter 本身不会输出任何东西，它只是一份"每行怎么排"的说明书。
    # 下面两个出口都共用它，所以屏幕和文件的格式永远一致，不用写两遍。
    formatter = logging.Formatter(LOG_FORMAT, TIME_FORMAT)

    # ── 第五步：装出口 1 —— 屏幕 ─────────────────────────────────────
    # 装一个出口永远是同样的三步：建 → 套排版 → 挂到总开关上。
    console = logging.StreamHandler()  # 建：一个"往屏幕写"的出口
    console.setFormatter(formatter)  # 套：让它按上面那份说明书排版
    root.addHandler(console)  # 挂：挂到总开关上，从此开始生效

    # ── 第六步：装出口 2 —— 文件 ────────────────────────────────────
    # 先确保 logs 目录存在。两个参数的意思：
    #   parents=True     父目录也不存在就一并建出来（相当于 Linux 的 mkdir -p）
    #   exist_ok=True    已经存在就当没事，不报错
    #                    不写这个参数的话，第二次启动会因为"目录已存在"直接崩
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    # encoding="utf-8" 是 Windows 上必须写的：不写就按系统默认编码（中文系统是 GBK），
    # 中文日志落盘就会变成乱码。
    file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    file_handler.setFormatter(formatter)  # 跟屏幕用同一份排版规则
    root.addHandler(file_handler)  # 挂上去

    # 走到这里，两个出口都装好了，函数结束。


# ==== 附：其他文件怎么用这套日志（下面只是说明，不是本文件的代码）====
#
#   业务文件里（endpoints/users.py 等）只写两行：
#       import logging
#       logger = logging.getLogger(__name__)      __name__ 自动等于 "app.api.v1.endpoints.users"
#
#   想记录就打一句：
#       logger.info("行程生成完成，共 %d 天", len(days))
#
#   注意：其他文件不要 import 这个 logging.py。灯已经装好了，它们只需要自己按开关。
#
#   级别怎么选：
#       logger.debug(...)     细节、变量值
#       logger.info(...)      正事办成了
#       logger.warning(...)   有点不对劲但能继续
#       logger.error(...)     这次失败了
#       logger.exception(...) 在 except 块里用，会自动附上出错堆栈
