"""Process-local scheduling for a single-user stdio service."""
import asyncio
import json
import sqlite3
from pathlib import Path
from contextlib import AsyncExitStack, suppress
from datetime import datetime
from pydantic import BaseModel
from pydantic_core import to_json
from . import browser, parsers, performance, public_cache, runtime
from time import monotonic

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent


INDEPENDENT = set(public_cache.PUBLIC) | {
    "fudan_system_status",
    "fudan_venue_grab_status", "fudan_venue_grab_schedule", "fudan_venue_grab_cancel",
}


FAST_READS = {"fudan_elearning_courses", "fudan_elearning_course_updates",
              "fudan_elearning_assignment_detail"}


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


def wire_schema(schema, *, result=False):
    """Minimize the published copy without changing input defaults or server validation."""
    if not isinstance(schema, dict):
        return schema
    # JSON Schema accepts a union of types. Only shorten simple nullable output
    # fields. A reference, enum or const may independently prohibit null.
    if result and "anyOf" in schema and schema.keys() <= {"anyOf", "default", "title"}:
        cases = schema["anyOf"]
        if (isinstance(cases, list) and len(cases) == 2 and cases[1] == {"type": "null"}
                and isinstance(cases[0], dict) and cases[0].get("type") in
                ("string", "integer", "number", "boolean", "array", "object")
                and cases[0].keys() <= {"type", "format", "items", "additionalProperties"}
                and schema.get("default") is None):
            inner = wire_schema(cases[0], result=True)
            inner["type"] = [inner["type"], "null"]
            return inner
    out = {}
    for key, item in schema.items():
        if key == "title" and isinstance(item, str):
            continue
        if result and key == "default" and item is None:
            continue
        if key in ("properties", "$defs", "patternProperties", "dependentSchemas"):
            out[key] = {k: wire_schema(v, result=result) for k, v in item.items()}
        elif key in ("oneOf", "allOf", "anyOf", "prefixItems"):
            out[key] = [wire_schema(v, result=result) for v in item]
        elif key in ("items", "additionalProperties", "not", "if", "then", "else", "contains"):
            out[key] = wire_schema(item, result=result)
        else:
            out[key] = item
    return out


class CampusMCP(FastMCP):
    async def list_tools(self):
        if getattr(self, "_published", None) is not None:
            return list(self._published)
        return await super().list_tools()

    async def prepare(self, *, serving=False):
        from .schema import finish_registration, published_result
        finish_registration()
        self._serving = serving
        # Called after module and read-only filtering, once per stdio event loop.
        self._published = None
        tools = await super().list_tools()
        if serving:
            self._published = tuple(t.model_copy(update={
                "inputSchema": wire_schema(t.inputSchema),
                "outputSchema": published_result(t.name, wire_schema(t.outputSchema, result=True)),
            }) for t in tools)
        self._catalog = {tool.name: tool for tool in tools}
        self._profile = asyncio.Lock()
        self._public = asyncio.Semaphore(2)
        self._pending = {}
        self._generation = 0
        self._diagnostic = asyncio.Lock()
        self._canvas = asyncio.Lock()
        self._pressure = asyncio.Lock()
        self._backoff = runtime.Backoff()

    async def _invoke(self, name, arguments, tool, *, queued_at=None):
        if name == "fudan_system_status":
            _, data = await super().call_tool(name, arguments)
            if data.get("diagnostics") is None:
                data.pop("diagnostics", None)
            return [TextContent(type="text", text=to_json(data).decode())], data
        root = browser.state_dir()
        managed = self._serving and not name.startswith("fudan_venue_")
        protect = managed and bool(tool.annotations and tool.annotations.readOnlyHint)
        limited = managed and runtime.low()
        agenda = name == "fudan_academic_overview"
        args = arguments or {}
        ddl = agenda and (args.get("view") == "assignments" or args.get("window") == "overdue")
        fast = (managed and not limited and (name in FAST_READS or ddl)
                and (root / "elearning-session.json").is_file())
        gate = self._canvas if fast else self._public if name in INDEPENDENT else self._profile
        start = queued_at if queued_at is not None else monotonic()
        stats = performance.Activity()
        async with AsyncExitStack() as stack:
            exclusive = False

            async def profile_lane():
                nonlocal exclusive
                if not exclusive:
                    await stack.enter_async_context(self._profile)
                    if managed:
                        await stack.enter_async_context(runtime.slot(root, "private-read"))
                    exclusive = True

            try:
                async with runtime.wait_budget():
                    if managed:
                        browser.private_dir(root)
                    if gate is self._profile:
                        # Mixed agendas also use Canvas. Take locks in the same order
                        # as a fast read that must fall back to authentication.
                        if agenda and managed:
                            await stack.enter_async_context(self._canvas)
                            await stack.enter_async_context(runtime.slot(root, "canvas-read"))
                        await profile_lane()
                    else:
                        await stack.enter_async_context(gate)
                        if managed:
                            await stack.enter_async_context(runtime.slot(
                                root, "canvas-read" if fast else "notice", 1 if fast or limited else 2))
                    if limited:
                        await stack.enter_async_context(self._pressure)
                        await stack.enter_async_context(runtime.slot(root, "low-memory"))
                        await browser.discard_pooled_browser()
            except TimeoutError:
                await self.record(name, start, monotonic(), "queue_timeout", mode="queue")
                raise ToolError("前一项查询尚未结束，本次未执行。请稍后再试。") from None
            acquired = monotonic()
            blocked = protect and self._backoff.blocked(name)
            cache_only = blocked and public_cache.indexed(name, arguments) and not (arguments or {}).get("refresh")
            if blocked and not cache_only:
                await self.record(name, start, acquired, "cooldown", mode="queue")
                raise ToolError(runtime.COOLDOWN_MESSAGE)
            if cache_only:
                stack.callback(runtime.index_cache_only.reset, runtime.index_cache_only.set(True))
            stack.callback(runtime.managed.reset, runtime.managed.set(managed))
            stack.callback(runtime.elearning_fast.reset, runtime.elearning_fast.set(profile_lane if fast else None))
            token = performance.activity.set(stats)
            try:
                result = await super().call_tool(name, arguments)
            except Exception:
                await self.record(name, start, acquired, "tool_error", stats=stats)
                raise
            finally:
                performance.activity.reset(token)
        pictures = []
        if isinstance(result, CallToolResult):  # Pictures travel beside the structured result.
            pictures = [block for block in result.content if block.type == "image"]
            result = result.content, result.structuredContent
        if not isinstance(result, tuple) or not tool.outputSchema:
            return result
        _, data = result
        if cache_only and data.get("status") == "request_failed":
            await self.record(name, start, acquired, "cooldown", mode="queue")
            raise ToolError(runtime.COOLDOWN_MESSAGE)
        from_cache = stats.page_cache_hits and not stats.requests
        if protect and not cache_only and not from_cache:
            self._backoff.observe(name, data.get("status"))
        if data.get("status") in {"ok", "empty", "partial"}:
            schema = tool.outputSchema
            data = compact(data, schema, schema.get("$defs", {}))
        encoded = to_json(data)
        mode = data.get("transport") or ("shared_cache" if from_cache else "browser" if stats.browser else
                                         "http" if stats.requests or stats.login_ms else "live")
        size = len(encoded) + sum(len(block.data) for block in pictures)
        await self.record(name, start, acquired, data.get("status"), size, mode, stats)
        return [TextContent(type="text", text=encoded.decode()), *pictures], data

    async def record(self, name, start, acquired, status, size=0, mode="live", stats=None):
        if not self._serving:
            return
        stats = stats or performance.Activity()
        event = (name, datetime.now(parsers.TZ).isoformat(timespec="milliseconds"), status,
                 round((monotonic()-start)*1000), round((acquired-start)*1000), size, mode,
                 stats.launches, stats.requests, stats.network_ms, stats.login_ms)
        with suppress(sqlite3.Error, OSError):
            await asyncio.to_thread(performance.record, browser.state_dir(), event,
                                    network_wall_ms=stats.network_wall_ms, phases_ms=stats.phases_ms)

    async def health(self, probe, days=None):
        from . import grab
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
        health_status = "ok"
        if "fudan_venue_grab_status" in self._catalog and grab.root_dir().exists():
            try:
                counts = await asyncio.to_thread(performance.task_counts, grab.root_dir())
            except (OSError, sqlite3.Error, ValueError):
                health_status = "partial"
        history = {}
        with suppress(sqlite3.Error, OSError):
            history = await asyncio.to_thread(metrics, days)
        cached = 0
        with suppress(OSError, sqlite3.Error):
            cached = await asyncio.to_thread(public_cache.count, browser.state_dir())
        detail = None
        if days:
            from . import auto_cancel
            detail = {"available_mib": runtime.available_mib(), "low_memory": runtime.low(),
                      "shared_entries": cached, "days": days, "max_events": performance.MAX_EVENTS,
                      **performance.service_memory(),
                      "live_ms": "服务端分位数扣除排队，排除缓存及合并。after_idle 为同工具间隔至少 60 秒，"
                                 "repeat 为连续查询，仅分组成功实查。network_ms 累加各次请求，"
                                 "network_wall_ms 合并重叠请求，两者均可能与认证重叠。"}
            for filename in (performance.JOURNAL, public_cache.DATABASE):
                with suppress(OSError):
                    detail[filename] = (browser.state_dir() / filename).stat().st_size
            with suppress(OSError, sqlite3.Error, ValueError):
                if guard := await asyncio.to_thread(auto_cancel.diagnostics, browser.state_dir()):
                    detail["auto_cancel"] = guard
        if health_status == "partial":
            detail = {**(detail or {}), "task_counts": "任务库暂时无法读取，任务数量未知。"}
        return Health(status=health_status, version="0.2.59", diagnostics=detail, rss_kib=rss, task_counts=counts,
                      browser_active=bool(browser._idle_pool and browser._idle_pool.context),
                      pending=max(0,len(self._pending)-1), cached=cached,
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

        if name.startswith("fudan_venue_") or name == "fudan_system_status":
            return await self._read(name, arguments, tool)
        start = monotonic()
        seconds = runtime.READ_LONG_SECONDS if name in {
            "fudan_elearning_read_file", "fudan_academic_overview"
        } else runtime.READ_SECONDS
        with runtime.request_budget():
            deadline = asyncio.timeout(seconds)
            try:
                async with deadline:
                    return await self._read(name, arguments, tool)
            except TimeoutError:
                if not deadline.expired():
                    raise
                await self.record(name, start, start, "read_timeout")
                raise ToolError(f"查询超过总时限 {seconds:g} 秒，已停止。可缩小查询范围。") from None

    async def _read(self, name, arguments, tool):
        refresh = False
        if name in public_cache.REFRESHABLE and arguments:
            arguments = arguments.copy()
            refresh = arguments.pop("refresh", False)
            if type(refresh) is not bool:
                raise ToolError("refresh 必须为布尔值。")
        fields = tool.inputSchema["properties"]
        canonical = arguments or {}
        if canonical and not name.startswith("fudan_venue_"):
            # Match explicit defaults and omitted arguments; never conflate True and 1.
            canonical = {k:v for k,v in canonical.items()
                         if "default" not in fields[k] or type(v) is not type(fields[k]["default"])
                         or v != fields[k]["default"]}
            if name == "fudan_academic_overview":
                default_window = "today" if canonical.get("view", "agenda") == "agenda" else "week"
                if canonical.get("window") == default_window:
                    canonical.pop("window")
        key = (name, json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
        flight = (self._generation, key, refresh)
        if flight in self._pending:
            t = monotonic()
            try:
                async with runtime.wait_budget():
                    joined = await asyncio.shield(self._pending[flight])
            except TimeoutError:
                await self.record(name, t, monotonic(), "queue_timeout", mode="queue")
                raise ToolError("相同查询仍未结束，本次未另发请求。") from None
            if isinstance(joined, tuple):
                await self.record(name, t, monotonic(), joined[1].get("status"),
                                  len(joined[0][0].text.encode()), "joined")
            return joined
        future = asyncio.get_running_loop().create_future()
        self._pending[flight] = future
        try:
            if public_cache.indexed(name, arguments):
                # Cache public pages independently of user-entered filters.
                result = await self._invoke(name, dict(arguments or {}, refresh=refresh), tool)
            elif self._serving and name in public_cache.TTL:
                result = await self._cached_read(key, arguments, tool, refresh)
            else:
                result = await self._invoke(name, arguments, tool)
            future.set_result(result)
            return result
        except asyncio.CancelledError:
            if not future.done():
                future.set_exception(ToolError("原查询已中止，本次未另发请求。"))
                future.exception()
            raise
        except Exception as exc:
            future.set_exception(exc)
            future.exception()  # The initiating caller also receives the exception.
            raise
        finally:
            self._pending.pop(flight, None)

    async def _cached_read(self, key, arguments, tool, refresh):
        name = key[0]
        root = browser.state_dir()
        browser.private_dir(root)
        ttl = public_cache.TTL[name]
        scope = public_cache.scope_for(root, name)
        started = monotonic()

        async def lookup():
            if refresh or not scope:
                return None
            checked = monotonic()
            with suppress(sqlite3.Error, OSError, ValueError, OverflowError):
                hit = await asyncio.to_thread(public_cache.exchange, root, key, ttl=ttl, scope=scope)
                if not hit and name == "fudan_jw_teaching_week":
                    from .academic import cached_week
                    hit = await asyncio.to_thread(cached_week, root, scope, arguments)
                if hit and public_cache.scope_for(root, name) == scope:
                    text, data = hit
                    await self.record(name, started, checked, "ok", len(text.encode()), "shared_cache")
                    return [TextContent(type="text", text=text)], data
            return None

        # A concurrent refresh only replaces a valid entry on a definitive response.
        hit = await lookup()
        if hit:
            return hit
        async with AsyncExitStack() as leases:
            try:
                async with runtime.wait_budget():
                    await leases.enter_async_context(public_cache.key_slot(root, key))
            except TimeoutError:
                await self.record(name, started, monotonic(), "queue_timeout", mode="queue")
                raise ToolError("同类查询仍在进行，请稍后再查。") from None
            hit = await lookup()
            if hit:
                return hit
            token = runtime.refreshing.set(refresh)
            try:
                result = await self._invoke(name, arguments, tool, queued_at=started)
            finally:
                runtime.refreshing.reset(token)
            if scope and isinstance(result, tuple):
                blocks, data = result
                status = data.get("status")
                if status in {"ok", "empty", "login_required"}:
                    remove = status != "ok" or not data.get("fetched_at")
                    with suppress(sqlite3.Error, OSError):
                        await asyncio.to_thread(public_cache.exchange, root, key, blocks[0].text,
                                                ttl, invalidate=remove, scope=scope)
            return result
