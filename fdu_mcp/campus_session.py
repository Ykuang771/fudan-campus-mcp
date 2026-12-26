"""Reuse the campus services' authenticated cookies within one MCP process."""
from contextlib import suppress
from dataclasses import dataclass, field
from time import monotonic, time
from types import SimpleNamespace

from . import browser, http_session

DOMAINS = {"zlapp.fudan.edu.cn", "my.fudan.edu.cn", "ecard.fudan.edu.cn", "fudan.edu.cn"}
SESSION_TTL = 15 * 60


class BrowserNeeded(Exception):
    """An authenticated read needs the official browser sign-in flow."""


@dataclass
class Session:
    key: tuple
    deadline: float
    cookies: list[dict] = field(repr=False)


_session: Session | None = None


def _cookies(values):
    now = time()
    return [cookie for cookie in values if cookie["domain"].lstrip(".").lower() in DOMAINS
            and (cookie["expires"] == -1 or cookie["expires"] > now)]


async def read(root, request, reader, *, start_direct=False):
    global _session
    profile = (root / "chromium").stat()
    key = (root, profile.st_dev, profile.st_ino)
    saved = _session
    cookies = []
    if saved and saved.key == key and monotonic() < saved.deadline:
        cookies = _cookies(saved.cookies)
    if cookies or start_direct:
        try:
            client = await http_session.new_context(
                storage_state={"cookies": cookies, "origins": []}, user_agent="Mozilla/5.0", scope=("campus", root),
            )
        except browser.BrowserError:
            client = None
        if client is not None:
            try:
                result = await reader(SimpleNamespace(request=client), root, request, api_only=True)
            except BrowserNeeded:
                pass
            else:
                if result.status in {"ok", "empty", "partial"}:
                    with suppress(browser.BrowserError, KeyError, TypeError, ValueError):
                        updated = _cookies((await client.storage_state())["cookies"])
                        if updated:
                            deadline = saved.deadline if cookies else monotonic() + SESSION_TTL
                            _session = Session(key, deadline, updated)
                return result
            finally:
                await client.dispose()

    if not cookies:
        _session = None
    async with browser.browser(root) as context:
        if cookies:
            with suppress(browser.BrowserError):
                await context.add_cookies(cookies)
        result = await reader(context, root, request)
        if result.status in {"ok", "empty", "partial"}:
            with suppress(browser.BrowserError, KeyError, TypeError, ValueError):
                cookies = _cookies(await context.cookies())
                if cookies:
                    deadline = saved.deadline if _session is saved and saved is not None else monotonic() + SESSION_TTL
                    _session = Session(key, deadline, cookies)
        return result
