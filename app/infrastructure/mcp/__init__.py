"""MCP 协议相关：client.py 负责统一调用与并行（asyncio.gather），
servers/ 下是 3 个各自封装一个数据源的独立服务。

约定：Client 对上只暴露 ToolResult 形状（见 app/core/types.py），
上层不需要知道 MCP 协议细节。
"""
