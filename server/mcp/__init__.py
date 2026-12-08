"""MCP 服务领域包：存储、配置解析/清单、目录、诊断与工具注册。

HTTP 入口仍在 ``server/routes/mcp.py``；这里只放不依赖 FastAPI 的领域逻辑。
新增 MCP 子模块直接放在本包，不要在 ``server/`` 根下再建 ``mcp_xxx.py``。
"""
