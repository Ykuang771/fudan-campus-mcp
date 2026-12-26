"""Process-local scheduling for a single-user stdio service."""
import asyncio
from collections import OrderedDict
import json
import sqlite3
from pathlib import Path
from contextlib import AsyncExitStack, suppress
from datetime import datetime
from pydantic import BaseModel
from . import browser, parsers, performance, public_cache
from time import monotonic

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import TextContent


# Only public lists may outlive a request. Keep the original fetched_at.
PUBLIC_TTL = {"fudan_jw_notices": 90, "fudan_school_notices": 90, "fudan_library_occupancy": 10}
INDEPENDENT = set(PUBLIC_TTL) | {
    "fudan_system_status",
    "fudan_venue_grab_status", "fudan_venue_grab_schedule", "fudan_venue_grab_cancel",
}


def compact(value, schema, definitions):
    """Drop only declared, optional nulls. Preserve required nulls and opaque maps."""
    if value is None:
        return None
    for branch in schema.get("anyOf", ()):
        if branch.get("type") != "null":
            schema = branch
            break
    if "$ref" in schema:
        schema = definitions.get(schema["$ref"].split("/")[-1], {})
    if isinstance(value, list) and "items" in schema:
        return [compact(row, schema["items"], definitions) for row in value]
    if isinstance(value, dict) and "properties" in schema:
        fields = schema["properties"]
        required = schema.get("required", ())
        return {key: compact(item, fields.get(key, {}), definitions)
                for key, item in value.items() if item is not None or key in required or key not in fields}
    return value


class Health(BaseModel):
    status: str
    version: str
    rss_kib: int | None = None
    browser_active: bool
    pending: int
    cached: int
    task_counts: dict[str, int]
    recent: dict[str, dict]
    probe: dict | None = None
    diagnostics: dict | None = None


def metrics(days=None):
    return performance.history(browser.state_dir(), days)


class CampusMCP(FastMCP):
    async def prepare(self, *, serving=False):
        self._serving = serving
        # Called after module and read-only filtering, once per stdio event loop.
        self._catalog = {tool.name: tool for tool in await self.list_tools()}
        self._profile = asyncio.Lock()
        self._public = asyncio.Semaphore(2)
        self._pending = {}
        self._recent = OrderedDict()
        self._generation = 0
        self._diagnostic = asyncio.Lock()

    async def _invoke(self, name, arguments, tool):
        if name == "fudan_system_status":
            _, data = await super().call_tool(name, arguments)
            if data.get("diagnostics") is None:
                data.pop("diagnostics", None)
            return [TextContent(type="text", text=json.dumps(data, ensure_ascii=False, separators=(",", ":")))], data
        gate = self._public if name in INDEPENDENT else self._profile
        start = monotonic()
        stats = performance.Activity()
        async with AsyncExitStack() as stack:
            try:
                async with asyncio.timeout(15):
                    await stack.enter_async_context(gate)
                    if self._serving and name in public_cache.NAMES:
                        await stack.enter_async_context(public_cache.notice_slot(browser.state_dir()))
            except TimeoutError:
                await self.record(name, start, monotonic(), "queue_timeout", mode="queue")
                raise ToolError("前一项查询尚未结束，本次未执行。请稍后再试。") from None
            acquired = monotonic()
            token = performance.activity.set(stats)
            try:
                result = await super().call_tool(name, arguments)
            except Exception:
                await self.record(name, start, acquired, "tool_error", stats=stats)
                raise
            finally:
                performance.activity.reset(token)
        if not isinstance(result, tuple) or not tool.outputSchema:
            return result
        _, data = result
        if data.get("status") in {"ok", "empty", "partial"}:
            schema = tool.outputSchema
            data = compact(data, schema, schema.get("$defs", {}))
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        mode = data.get("transport") or ("browser" if stats.browser else "http" if stats.requests else "live")
        await self.record(name, start, acquired, data.get("status"), len(text.encode()), mode, stats)
        return [TextContent(type="text", text=text)], data

    async def record(self, name, start, acquired, status, size=0, mode="live", stats=None):
        if not self._serving:
            return
        stats = stats or performance.Activity()
        event = (name, datetime.now(parsers.TZ).isoformat(timespec="seconds"), status,
                 round((monotonic()-start)*1000), round((acquired-start)*1000), size, mode,
                 stats.launches, stats.requests, stats.network_ms, stats.login_ms)
        with suppress(sqlite3.Error, OSError):
            await asyncio.to_thread(performance.record, browser.state_dir(), event)

    async def health(self, probe, days=None):
        from . import grab
        from collections import Counter
        if not hasattr(self, "_catalog"):
            await self.prepare()
        info = None
        if probe:
            calls = {"academic":"jw_teaching_week", "library":"library_occupancy",
                     "canteen":"canteen_crowd", "elearning":"elearning_courses",
                     "venue":"venue_my_bookings", "forum":"forum_latest", "ecard":"ecard"}
            name = "fudan_" + calls[probe]
            if name not in self._catalog:
                info = {"status":"disabled"}
            elif self._diagnostic.locked() or self._profile.locked():
                info = {"status":"busy"}
            else:
                async with self._diagnostic:
                    t = monotonic()
                    args = {"size":1} if probe == "venue" else {"limit":1} if probe == "forum" else {}
                    _, result = await self._invoke(name, args, self._catalog[name])
                    info = {"tool":name, "status":result["status"], "ms":round(1000*(monotonic()-t))}
        rss = None
        with suppress(OSError, IndexError, ValueError):
            rss = int(Path("/proc/self/status").read_text().split("VmRSS:")[1].split()[0])
        counts = {}
        if "fudan_venue_grab_status" in self._catalog and grab.root_dir().exists():
            counts = dict(Counter(t.status for t in await asyncio.to_thread(grab.load_tasks)))
        history = {}
        with suppress(sqlite3.Error, OSError):
            history = await asyncio.to_thread(metrics, days)
        detail = None
        if days:
            detail = {"days": days, "max_events": performance.MAX_EVENTS,
                      "service_memory_kib": performance.cgroup_memory_kib(),
                      "live_ms": "实测调用耗时，扣除排队，排除缓存及合并等待；网络和认证仅统计已接入的路径"}
            for filename in (performance.JOURNAL, public_cache.DATABASE):
                with suppress(OSError):
                    detail[filename] = (browser.state_dir() / filename).stat().st_size
        return Health(status="ok", version="0.2.1", diagnostics=detail, rss_kib=rss, task_counts=counts,
                      browser_active=bool(browser._idle_pool and browser._idle_pool.context),
                      pending=max(0,len(self._pending)-1), cached=sum(t>monotonic() for t,_ in self._recent.values()),
                      recent={k:v for k,v in history.items() if k in self._catalog}, probe=info)

    async def call_tool(self, name, arguments):
        if not hasattr(self, "_catalog"):
            await self.prepare()
        tool = self._catalog.get(name)
        if tool is None:
            return await super().call_tool(name, arguments)
        if set(arguments or {}) - set(tool.inputSchema["properties"]):
            raise ToolError("参数名称无效，请刷新工具列表；本次未执行。")
        if not (tool.annotations and tool.annotations.readOnlyHint):
            # Never merge writes, or join reads across a write boundary.
            self._generation += 1
            try:
                return await self._invoke(name, arguments, tool)
            finally:
                self._generation += 1

        refresh = False
        if name in public_cache.NAMES and arguments:
            arguments = arguments.copy()
            refresh = arguments.pop("refresh", False)
            if type(refresh) is not bool:
                raise ToolError("refresh 必须为布尔值。")
        key = (name, json.dumps(arguments or {}, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
        cached = self._recent.get(key)
        if cached and not refresh:
            if monotonic() < cached[0]:
                t = monotonic()
                await self.record(name, t, t, "ok", len(cached[1][0][0].text.encode()), "cache")
                return cached[1]
            self._recent.pop(key)
        flight = (self._generation, key, refresh)
        if flight in self._pending:
            t = monotonic()
            joined = await asyncio.shield(self._pending[flight])
            if isinstance(joined, tuple):
                await self.record(name, t, monotonic(), joined[1].get("status"),
                                  len(joined[0][0].text.encode()), "joined")
            return joined
        future = asyncio.get_running_loop().create_future()
        self._pending[flight] = future
        try:
            ttl = PUBLIC_TTL.get(name)
            shared = self._serving and name in public_cache.NAMES
            if shared and refresh:
                with suppress(sqlite3.Error, OSError):
                    await asyncio.to_thread(public_cache.exchange, browser.state_dir(), key, invalidate=True)
            if shared and not refresh:
                start = monotonic()
                with suppress(sqlite3.Error, OSError, ValueError):
                    hit = await asyncio.to_thread(public_cache.exchange, browser.state_dir(), key, ttl=ttl)
                    if hit:
                        text, data = hit
                        result = ([TextContent(type="text", text=text)], data)
                        await self.record(name, start, start, "ok", len(text.encode()), "shared_cache")
                        future.set_result(result)
                        return result
            result = await self._invoke(name, arguments, tool)
            if (ttl and isinstance(result, tuple) and result[1].get("status") == "ok"
                    and result[1].get("fetched_at") and len(result[0][0].text) <= 32000):
                if shared:
                    with suppress(sqlite3.Error, OSError):
                        await asyncio.to_thread(public_cache.exchange, browser.state_dir(), key,
                                                result[0][0].text, ttl)
                    self._recent.pop(key, None)
                else:
                    self._recent[key] = (monotonic() + ttl, result)
                if len(self._recent) > 24:
                    self._recent.popitem(last=False)
            future.set_result(result)
            return result
        except asyncio.CancelledError:
            future.cancel()
            raise
        except Exception as exc:
            future.set_exception(exc)
            future.exception()  # The initiating caller also receives the exception.
            raise
        finally:
            self._pending.pop(flight, None)
