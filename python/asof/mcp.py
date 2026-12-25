"""Search and read as tools for an agent, over the Model Context Protocol.

The date is in the address, http://localhost:8080/mcp/2024-09-11T00:00:00Z, which whoever runs the agent sets. The
tools have no date to fill in, so the agent cannot ask for anything later. Adding ?without=polymarket,kalshi keeps pages
that contain one of these words from it.
"""

from collections.abc import Callable
from contextlib import asynccontextmanager

import mcp_types as t
from fastapi import HTTPException
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.requests import Request
from starlette.responses import JSONResponse

from .search import as_result, mentions
from .times import CutoffError, parse_cutoff

PAGE_CHARS = 12_000
TOOLS = [
    t.Tool(
        name="search",
        description="Search the news. Returns titles, addresses, dates and a passage from each page. "
        "It matches words, so use the names and terms an article would use.",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "days": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Only pages saved in the last so many days. Use it for the latest news.",
                },
                "max_results": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
            },
            "required": ["query"],
        },
    ),
    t.Tool(
        name="read",
        description="Read the text of a page, by the address a search returned.",
        input_schema={
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    ),
]


class Tools:
    """An ASGI app that serves /<date>."""

    def __init__(self, services, allow: Callable[[Request], None]):
        self.services = services
        self.allow = allow
        server = Server("asof", on_list_tools=self._list, on_call_tool=self._call)
        self.sessions = StreamableHTTPSessionManager(server, json_response=True, stateless=True)

    @asynccontextmanager
    async def running(self):
        async with self.sessions.run():
            yield

    async def __call__(self, scope, receive, send) -> None:
        request = Request(scope, receive)
        try:
            self.allow(request)
            scope["cutoff"] = parse_cutoff(scope["path"].rsplit("/", 1)[-1])
            words = request.query_params.get("without", "").lower().split(",")
            scope["without"] = tuple(w.strip() for w in words if w.strip())
        except HTTPException as e:
            return await JSONResponse({"detail": e.detail}, e.status_code, e.headers)(scope, receive, send)
        except CutoffError as e:
            return await JSONResponse({"detail": str(e)}, 400)(scope, receive, send)
        await self.sessions.handle_request(scope, receive, send)

    async def _list(self, context, params) -> t.ListToolsResult:
        return t.ListToolsResult(tools=TOOLS)

    async def _call(self, context, params) -> t.CallToolResult:
        tool = {"search": self._search, "read": self._read}[params.name]
        scope = context.request.scope
        answer = await tool(scope["cutoff"], scope["without"], **(params.arguments or {}))
        return t.CallToolResult(content=[t.TextContent(type="text", text=answer)])

    async def _search(
        self, cutoff, without, query: str, days: int | None = None, max_results: int = 8
    ) -> str:
        hits = await self.services.search.search(query, cutoff, max_results, days=days, without=without)
        found = [as_result(h, cutoff, 500, 0) for h in hits]
        return (
            "\n\n".join(
                f"{r['title']}\n{r['url']}\nsaved {r['capture_time'][:16]}"
                + (f", published {r['date'][:10]}" if r["date"] else "")
                + f"\n{r['snippet']}"
                for r in found
            )
            or "Nothing found."
        )

    async def _read(self, cutoff, without, url: str) -> str:
        page = await self.services.fetcher.fetch(url, cutoff)
        if page.status != "ok":
            return f"Could not read it: {page.error}"
        if mentions(url + page.content, without):
            return "Could not read it: this page is blocked here."
        text = page.content[:PAGE_CHARS]
        more = (
            f"\n\n[{len(page.content) - PAGE_CHARS} more characters]"
            if len(page.content) > PAGE_CHARS
            else ""
        )
        return f"{page.title or page.url}\nsaved {page.capture_time[:16]}\n\n{text}{more}"
