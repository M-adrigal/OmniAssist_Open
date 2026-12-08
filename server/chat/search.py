"""搜索场景分类与结果格式化（Tavily / DeepSeek）。

纯函数，不读配置、不发请求以外的事；调用方负责传 api_key/provider。
"""
from datetime import datetime


SCENARIO_CONFIG = {
    "realtime": {
        "search_depth": "advanced",
        "max_results": 3,
        "append_date": True,
    },
    "factual": {
        "search_depth": "basic",
        "max_results": 3,
        "append_date": False,
    },
    "latest": {
        "search_depth": "advanced",
        "max_results": 5,
        "append_date": True,
    },
    "howto": {
        "search_depth": "basic",
        "max_results": 3,
        "append_date": False,
    },
    "comparison": {
        "search_depth": "advanced",
        "max_results": 5,
        "append_date": False,
    },
    "local": {
        "search_depth": "basic",
        "max_results": 3,
        "append_date": True,
    },
    "general": {
        "search_depth": "basic",
        "max_results": 3,
        "append_date": False,
    },
}


def _classify_query(query: str) -> str:
    """根据用户问题内容分类场景"""
    q = query.lower()

    realtime_keywords = [
        "新闻", "快讯", "最新消息", "突发", "刚刚",
        "今天", "现在", "当前", "实时", "此刻", "今日",
        "直播", "比分", "赛程",
    ]
    if any(kw in q for kw in realtime_keywords):
        return "realtime"

    latest_keywords = [
        "最新版", "最新版本", "更新", "发布", "上线", "推出",
        "latest", "new version", "recent", "最近",
        "新功能", "新特性", "changelog", "release",
        "趋势", "动态", "进展", "前沿",
    ]
    if any(kw in q for kw in latest_keywords):
        return "latest"

    howto_keywords = [
        "怎么", "如何", "怎样", "教程", "步骤", "方法", "指南",
        "how to", "how do", "tutorial", "guide",
        "操作", "配置", "安装", "部署", "搭建", "设置",
        "入门", "上手",
    ]
    if any(kw in q for kw in howto_keywords):
        return "howto"

    comparison_keywords = [
        "对比", "比较", "区别", "差异", "哪个好", "哪个更好",
        "vs", "versus", "compare", "difference",
        "优缺点", "优劣", "选哪个", "推荐哪个",
        "和", "与", "还是",
    ]
    if any(kw in q for kw in comparison_keywords):
        if any(kw in q for kw in ["哪个", "选", "推荐", "对比", "比较", "区别", "差异", "vs"]):
            return "comparison"

    local_keywords = [
        "附近", "周边", "本地", "当地", "这里",
        "北京", "上海", "广州", "深圳", "杭州", "成都", "武汉", "南京",
        "交通", "限行", "地铁", "公交",
    ]
    if any(kw in q for kw in local_keywords):
        return "local"

    factual_keywords = [
        "什么是", "是谁", "定义", "解释", "含义", "概念",
        "what is", "who is", "define", "explain",
        "百科", "简介", "介绍",
    ]
    if any(kw in q for kw in factual_keywords):
        return "factual"

    return "general"


def _do_web_search_deepseek(query: str, api_key: str, cfg: dict) -> str:
    """用 DeepSeek 官方 Search 接口检索（¥5 / 1000 次成功请求）。

    与 Tavily 路径的三处差异，改之前先看：
    1. **不往 query 后面拼日期**。DeepSeek 支持 `after:` / `before:` 语法并自带
       时效性重排；把「2026年10月26日」塞进 query 会污染语义匹配。
    2. 结果自带 `summary`（600~800 字，专为给模型读设计）和 `authority`（权威性 0~4），
       格式化时优先用 summary，并标出权威性 ≥3 的结果。
    3. 失败必须显式说原因。余额不足 / Key 无效 / QPS 超限如果被吞成"没搜到"，
       用户会以为是搜不到，而不是配置没生效。
    """
    from server.search_client import SearchError, format_results, search
    try:
        data = search(query, api_key, count=cfg.get("max_results", 10), need_content=False)
    except SearchError as e:
        # 统一失败标记：工具层据此区分「这是故障」和「这是资料」，
        # 否则模型会把"搜索出错：余额不足"当成一条搜索结果继续编。
        return f"[搜索失败] {e}"
    return format_results(data.get("results") or [])


def _do_web_search(query: str, api_key: str, scenario: str = "general",
                   provider: str = "tavily") -> str:
    if not api_key:
        return ""

    cfg = SCENARIO_CONFIG.get(scenario, SCENARIO_CONFIG["general"])
    search_query = query

    if (provider or "tavily").strip().lower() == "deepseek":
        return _do_web_search_deepseek(search_query, api_key, cfg)

    if cfg["append_date"]:
        today_str = datetime.now().strftime("%Y年%m月%d日")
        search_query = f"{query} {today_str}"

    try:
        # 新版本 tavily SDK 使用 TavilyClient(api_key=...)；
        # 老版本仅提供 Client(api_key=...)，此处做兼容兜底。
        try:
            from tavily import TavilyClient
            client = TavilyClient(api_key=api_key)
        except (ImportError, AttributeError, TypeError):
            from tavily import Client
            client = Client(api_key=api_key)
        response = client.search(
            query=search_query,
            search_depth=cfg["search_depth"],
            max_results=cfg["max_results"],
        )

        if not response.get("results"):
            return ""

        parts = []
        answer = response.get("answer", "")
        if answer:
            parts.append(f"摘要: {answer}")

        for i, r in enumerate(response["results"], 1):
            title = r.get("title", "无标题")
            url = r.get("url", "")
            content = r.get("content", "无内容")
            if len(content) > 300:
                content = content[:300] + "..."
            parts.append(f"{i}. {title}\n   来源: {url}\n   {content}")

        return "\n\n".join(parts)
    except ImportError:
        return ""
    except Exception as e:
        return f"[搜索失败] {str(e)}"
