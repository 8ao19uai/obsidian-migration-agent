"""可选的 Tavily MCP 联网核对，仅允许读取官方语料记录的页面。"""

import json
from urllib.parse import urldefrag

from langchain_core.documents import Document
from langchain_core.tools import BaseTool, ToolException, tool
from langchain_mcp_adapters.client import MultiServerMCPClient
from mcp import McpError

from .filesystem import tool_text
from .rag import DOCUMENT_PROMPT, load_official_docs


WEB_TOOL = "fetch_official_page"


def _official_excerpt(text: str, url: str) -> str:
    """只有工具确认返回了请求的同一官方页面才采用正文。"""
    # Tavily MCP 常见输出是文本块。也接受服务端以 JSON 提供 results。
    expected = urldefrag(url).url
    if text.lstrip().startswith("{"):
        try:
            items = json.loads(text).get("results", [])
        except (ValueError, AttributeError):
            return ""
        for item in items:
            if not isinstance(item, dict):
                continue
            address, body = item.get("url"), item.get("raw_content")
            if isinstance(address, str) and isinstance(body, str) and urldefrag(address).url == expected:
                return body.strip()[:160]
        return ""
    urls = [line[5:].strip() for line in text.splitlines() if line.startswith("URL: ")]
    # 调用只请求一页。多个响应地址不能与这次提取一一对应，所以省略引用。
    if len(urls) != 1 or urldefrag(urls[0]).url != expected:
        return ""
    _, marker, body = text.partition("Raw Content:")
    return body.strip()[:160] if marker else ""


def official_web_tool(key: str) -> BaseTool:
    docs = {doc.metadata["chunk_id"]: doc for doc in load_official_docs()}
    client = MultiServerMCPClient({
        "tavily": {
            "transport": "streamable_http",
            "url": "https://mcp.tavily.com/mcp/",
            "headers": {"Authorization": f"Bearer {key}"},
        },
    })

    @tool(response_format="content_and_artifact")
    async def fetch_official_page(chunk_id: str) -> tuple[str, list[Document]]:
        """本地摘要不够时，给出已检索片段的编号，补查对应官方文档。"""
        source = docs.get(chunk_id)
        if source is None:
            return "请使用 retrieve_official_docs 返回的片段编号。", []
        # URL 和检索提示由受审查的语料映射得到。模型提供的编号
        # 不会被直接传给联网服务，用户的仓库路径也不在请求中。
        url = source.metadata["source_url"]
        try:
            tools = await client.get_tools(server_name="tavily")
            extract = next((item for item in tools if item.name == "tavily_extract"), None)
            if extract is None:
                return "Tavily MCP 未提供正文提取工具。", []
            response = await tool_text(extract, urls=[url], query=source.metadata["title"])
        except (OSError, ValueError, ToolException, McpError, ExceptionGroup):
            return "官方网页补查失败，可以继续使用已取得的官方摘要。", []
        excerpt = _official_excerpt(response, url)
        if not excerpt:
            return "未能从返回结果核验官方页面来源。", []
        found = Document(page_content=excerpt, metadata={
            **source.metadata, "chunk_id": f"live-{chunk_id}",
            "title": f"{source.metadata['title']}（联网片段）",
        })
        return DOCUMENT_PROMPT.format(page_content=excerpt, **found.metadata), [found]

    return fetch_official_page
