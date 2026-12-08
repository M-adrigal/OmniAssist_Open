"""chat 子包：把 routes/chat.py 拆成可单独阅读/测试的模块。

依赖方向：routes/chat.py → turn/persistence/commands → deps/events。
禁止子模块反向 import server.routes.chat（会形成循环）。
"""
