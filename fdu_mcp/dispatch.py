"""Process-local scheduling for a single-user stdio service."""
import asyncio
from collections import OrderedDict
import json
import sqlite3
from pathlib import Path
from contextlib import closing, suppress
from datetime import datetime
from pydantic import BaseModel
from . import browser, parsers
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


def metrics(event=None):
    """Bounded local journal. Never log parameters, content, identifiers or errors."""
    root = browser.state_dir()
    path = root / "timings.sqlite3"
    if not root.is_dir() or (event is None and not path.exists()):
        return {}
    with closing(sqlite3.connect(path, timeout=.25)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS timings(
            id INTEGER PRIMARY KEY, tool TEXT, at TEXT, status TEXT, ms INTEGER,
            queue INTEGER, bytes INTEGER, mode TEXT)""")
        if event:
            db.execute("INSERT INTO timings VALUES(NULL,?,?,?,?,?,?,?)", event)
            db.execute("DELETE FROM timings WHERE id <= (SELECT MAX(id)-2000 FROM timings)")
            return
        rows = db.execute("""SELECT t.tool,t.at,t.status,t.ms,t.queue,t.bytes,t.mode,
            a.mean,a.n,a.errors,a.last_ok FROM timings t JOIN (
            SELECT max(id) last, round(avg(ms)) mean, count(*) n,
            sum(status NOT IN ('ok','empty')) errors,
            max(CASE WHEN status IN ('ok','empty') THEN at END) last_ok
            FROM timings GROUP BY tool) a ON t.id=a.last""")
        return {row[0]:dict(zip(("at","status","ms","queue_ms","bytes","mode","mean_ms",
                                 "calls","errors","last_ok"),row[1:])) for row in rows}


class CampusMCP(FastMCP):
    async def prepare(self):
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
            return await super().call_tool(name, arguments)
        gate = self._public if name in INDEPENDENT else self._profile
        start = monotonic()
        try:
            async with asyncio.timeout(15):
                await gate.acquire()
        except TimeoutError:
            await self.record(name, start, start, "queue_timeout")
            raise ToolError("前一项查询尚未结束，本次未执行。请稍后再试。") from None
        acquired = monotonic()
        try:
            result = await super().call_tool(name, arguments)
        except Exception:
            await self.record(name, start, acquired, "tool_error")
            raise
        finally:
            gate.release()
        if not isinstance(result, tuple) or not tool.outputSchema:
            return result
        _, data = result
        if data.get("status") in {"ok", "empty", "partial"}:
            schema = tool.outputSchema
            data = compact(data, schema, schema.get("$defs", {}))
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        await self.record(name, start, acquired, data.get("status"), len(text.encode()), data.get("transport","live"))
        return [TextContent(type="text", text=text)], data

    async def record(self, name, start, acquired, status, size=0, mode="live"):
        event = (name, datetime.now(parsers.TZ).isoformat(timespec="seconds"), status,
                 round((monotonic()-start)*1000), round((acquired-start)*1000), size, mode)
        with suppress(sqlite3.Error, OSError):
            await asyncio.to_thread(metrics, event)

    async def health(self, probe):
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
            history = await asyncio.to_thread(metrics)
        return Health(status="ok", version="0.2.0", rss_kib=rss, task_counts=counts,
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

        key = (name, json.dumps(arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
        cached = self._recent.get(key)
        if cached:
            if monotonic() < cached[0]:
                t = monotonic()
                await self.record(name, t, t, "ok", len(cached[1][0][0].text.encode()), "cache")
                return cached[1]
            self._recent.pop(key)
        flight = (self._generation, key)
        if flight in self._pending:
            return await asyncio.shield(self._pending[flight])
        future = asyncio.get_running_loop().create_future()
        self._pending[flight] = future
        try:
            result = await self._invoke(name, arguments, tool)
            ttl = PUBLIC_TTL.get(name)
            if (ttl and isinstance(result, tuple) and result[1].get("status") == "ok"
                    and result[1].get("fetched_at") and len(result[0][0].text) <= 32000):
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
