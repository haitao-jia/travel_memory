"""3 个 MCP Server，各封装一个数据源，可以独立进程启动、独立复用：

    attraction.py    景点搜索（高德）
    weather.py       天气查询（高德）
    guide_rag.py     攻略检索（基于 text_store）

为什么拆成独立 Server：工具标准化接入、可单独调试、可单独部署。
（原住宿 server 已于 2026-11-22 下线）
"""
