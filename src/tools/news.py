"""News & web search tool — fetch web content and search for current information.

V2 implementation:
- search: Search web via Bing HTML (works in China, no API key needed)
- fetch: Get content from a URL
- fallback: DuckDuckGo HTML search as backup
"""

import json
import logging
import re

logger = logging.getLogger(__name__)


async def _fetch_url(url: str, timeout: int = 15) -> str:
    """Fetch and extract text content from a URL."""
    import httpx
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            resp = await client.get(url, headers={
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/120.0.0.0 Safari/537.36"),
            })
            resp.raise_for_status()
            text = resp.text
            content_type = resp.headers.get("content-type", "")

            # JSON API response
            if "json" in content_type:
                try:
                    data = resp.json()
                    return json.dumps(data, ensure_ascii=False, indent=2)[:5000]
                except Exception:
                    return text[:5000]

            # HTML — extract text
            if "html" in content_type:
                text = re.sub(r'<script[^>]*>.*?</script>', '', text, flags=re.DOTALL)
                text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL)
                text = re.sub(r'<[^>]+>', ' ', text)
                text = text.replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')
                text = text.replace('&quot;', '"').replace('&#39;', "'")
                text = re.sub(r'\s+', ' ', text).strip()

            return text[:5000]

    except Exception as e:
        logger.warning("fetch_url failed: %s", e)
        return ""


async def _search_web(query: str, max_results: int = 5) -> str:
    """Search web via Bing HTML (accessible in China, no API key)."""
    result = await _search_bing(query, max_results)
    if result:
        return result
    # Fallback
    result = await _search_duckduckgo(query, max_results)
    if result:
        return result
    return f"未找到关于「{query}」的相关结果。可以尝试换个关键词搜索，或手动提供网址用 fetch 获取。"


async def _search_bing(query: str, max_results: int = 5) -> str:
    """Search via Bing HTML scraping."""
    import httpx
    import urllib.parse

    try:
        encoded = urllib.parse.quote(query)
        url = f"https://www.bing.com/search?q={encoded}&count={max_results}"

        async with httpx.AsyncClient(follow_redirects=True, timeout=10) as client:
            resp = await client.get(url, headers={
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/120.0.0.0 Safari/537.36"),
            })
            resp.raise_for_status()
            html = resp.text

        results = []

        # Bing result items: <li class="b_algo"> ... <a href="url">title</a>
        for item in re.finditer(r'<li[^>]*class="b_algo"[^>]*>(.*?)</li>', html, re.DOTALL):
            block = item.group(1)

            # Extract link and title
            link_match = re.search(r'<a[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL)
            if not link_match:
                continue
            href = link_match.group(1)
            title = re.sub(r'<[^>]+>', '', link_match.group(2)).strip()

            # Extract snippet
            snippet = ""
            snippet_match = re.search(r'<p[^>]*>(.*?)</p>', block, re.DOTALL)
            if snippet_match:
                snippet = re.sub(r'<[^>]+>', '', snippet_match.group(1)).strip()

            if title and href:
                line = f"- {title}\n  {href}"
                if snippet:
                    line += f"\n  {snippet[:200]}"
                results.append(line)

            if len(results) >= max_results:
                break

        if not results:
            # Try alternate Bing HTML structure (newer layout)
            for item in re.finditer(
                r'<a[^>]*href="(https?://[^"]+)"[^>]*><h2[^>]*>(.*?)</h2></a>',
                html, re.DOTALL,
            ):
                href = item.group(1)
                title = re.sub(r'<[^>]+>', '', item.group(2)).strip()
                if title and not any(x in href for x in ('bing.com', 'microsoft.com')):
                    results.append(f"- {title}\n  {href}")
                if len(results) >= max_results:
                    break

        if results:
            return "搜索结果:\n" + "\n".join(results)
        return ""

    except Exception as e:
        logger.warning("bing_search failed: %s", e)
        return ""


async def _search_duckduckgo(query: str, max_results: int = 5) -> str:
    """Fallback search via DuckDuckGo HTML page."""
    import httpx
    import urllib.parse

    try:
        encoded = urllib.parse.quote(query)
        url = f"https://html.duckduckgo.com/html/?q={encoded}"

        async with httpx.AsyncClient(follow_redirects=True, timeout=10) as client:
            resp = await client.get(url, headers={
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36"),
            })
            resp.raise_for_status()
            html = resp.text

        results = []
        for match in re.finditer(
            r'<a[^>]*class="result__a"[^>]*href="([^"]*)"[^>]*>(.*?)</a>',
            html, re.DOTALL,
        ):
            href = match.group(1)
            title = re.sub(r'<[^>]+>', '', match.group(2)).strip()
            if title:
                results.append(f"- {title}\n  {href}")
            if len(results) >= max_results:
                break

        if results:
            return "搜索结果:\n" + "\n".join(results)
        return ""

    except Exception as e:
        logger.warning("duckduckgo_search failed: %s", e)
        return ""


def create_news_tool() -> dict:
    """Create a web search/fetch tool for the Agent."""

    async def _execute(tool_call_id: str, args: dict, signal: dict) -> dict:
        action = args.get("action", "search")
        query = args.get("query", "")

        if not query.strip():
            return {"content": [{"type": "text", "text": "请提供搜索关键词或 URL。"}]}

        if action == "fetch":
            content = await _fetch_url(query.strip())
            if not content:
                content = f"无法获取内容: {query}。可以尝试换个网址。"
        elif action == "search":
            max_results = args.get("max_results", 5)
            content = await _search_web(query.strip(), max_results)
        else:
            content = f"未知操作: {action}。支持: search, fetch"

        return {"content": [{"type": "text", "text": content}]}

    return {
        "name": "web",
        "description": "搜索网络信息或获取网页内容。用于查找新闻、资讯、技术文章等。"
                       "可以用 search 搜索关键词，或用 fetch 获取特定 URL 的内容。"
                       "如果 search 没找到结果，可以提示用户换关键词或手动提供网址。",
        "prompt_snippet": "Search the web for current information or fetch URL content",
        "prompt_guidelines": [
            "Use search to find recent news, information, and articles",
            "Use fetch to get the content of a specific URL when the user provides one",
            "如果 search 没找到结果，提示用户换关键词或提供网址",
        ],
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["search", "fetch"],
                    "description": "search=搜索关键词, fetch=获取指定 URL 内容",
                },
                "query": {
                    "type": "string",
                    "description": "搜索关键词（action=search时）或网页URL（action=fetch时）",
                },
                "max_results": {
                    "type": "integer",
                    "description": "最大结果数（仅 action=search 时有效）",
                    "default": 5,
                },
            },
            "required": ["action", "query"],
        },
        "execute": _execute,
    }
