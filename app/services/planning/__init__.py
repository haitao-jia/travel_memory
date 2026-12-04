"""行程规划。

    planning/
    ├── shared/    共用底座：MCP 工具封装、几何与转换、输出契约、PlannerState、提示词
    ├── plan/      生成阶段：nodes.py（五个业务节点）+ graph.py（图装配、plan）
    └── organize/  整理阶段：删/加景点之后，让模型把被改的那一天重排 + 重写说明

依赖方向只有一条：plan/、organize/ → shared/。
shared/ 里任何模块都不许反过来 import 这两个阶段，否则就成环了。
"""
