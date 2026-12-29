"""The WebVPN destinations used by this MCP. No caller-supplied hosts."""

import re
from urllib.parse import parse_qsl, urljoin, urlsplit

from .browser import WEBVPN, auth_html, auth_url
from .parsers import SourceError

VPN_HOST = "webvpn.fudan.edu.cn"
FORUM = WEBVPN + "/https/77726476706e69737468656265737421f6f853892a7e6e546b0086a09d1b203a46/api"
FORUM_AUTH = WEBVPN + "/https/77726476706e69737468656265737421f1e2559469366c45760785a9d6562c38/api"
DANKE = WEBVPN + "/https/77726476706e69737468656265737421f4f64f97227e6e546b0086a09d1b203a73/api"
IMAGE = WEBVPN + "/https/77726476706e69737468656265737421f9fa409b227e6e546b0086a09d1b203ab8"
TIMETABLE = WEBVPN + "/http/77726476706e69737468656265737421a1a70fca737e39032e46df/"
FORUM_PATH = urlsplit(FORUM).path
AUTH_PATH = urlsplit(FORUM_AUTH).path
DANKE_PATH = urlsplit(DANKE).path
TIMETABLE_PATH = urlsplit(TIMETABLE).path
THREAD_PATH = re.compile(re.escape(FORUM_PATH) + r"/holes/[1-9][0-9]{0,18}/floors\Z")
DIVISION_HOLES_PATH = re.compile(re.escape(FORUM_PATH) + r"/divisions/[1-9][0-9]{0,18}/holes\Z")
FLOOR_LIKE_PATH = re.compile(re.escape(FORUM_PATH) + r"/floors/[1-9][0-9]{0,18}/like/[01]\Z")
DANKE_GROUP_PATH = re.compile(re.escape(DANKE_PATH) + r"/group/[1-9][0-9]{0,18}\Z")
DANKE_COURSE_PATH = re.compile(re.escape(DANKE_PATH) + r"/courses/[1-9][0-9]{0,18}(?:/reviews)?\Z")
PICTURE_PATH = re.compile(r"/i/[0-9]{4}/[0-9]{1,2}/[0-9]{1,2}/[A-Za-z0-9_-]{1,100}\.(?:png|jpe?g|gif|webp)\Z", re.IGNORECASE)
PICTURE_MAX_BYTES = 7 << 20  # Below 10 MB in base64, the most that Claude takes for one picture.


async def fetch(context, url, *, method="GET", headers=None, data=None):
    """Send WebVPN requests only to the known application endpoints."""
    parts = urlsplit(url)
    if (parts.scheme, parts.netloc) != ("https", VPN_HOST) or parts.fragment:
        raise SourceError("invalid_input", "该地址不在复旦 WebVPN 的授权范围内。")
    try:
        keys = {key for key, _ in parse_qsl(parts.query, keep_blank_values=True, max_num_fields=8)}
    except ValueError:
        raise SourceError("invalid_input", "WebVPN 查询参数无法识别。") from None
    path = parts.path
    if method == "POST":
        allowed = (
            (path in (AUTH_PATH + "/login", AUTH_PATH + "/refresh") and not keys)
            or (THREAD_PATH.fullmatch(path) is not None and not keys)
            or (DIVISION_HOLES_PATH.fullmatch(path) is not None and not keys)
            or (FLOOR_LIKE_PATH.fullmatch(path) is not None and not parts.query and data is None)
        )
    elif method == "GET":
        allowed = (
            (path == FORUM_PATH + "/holes" and keys <= {"division_id", "length", "order", "tag", "start_time"})
            or (path == FORUM_PATH + "/divisions" and not keys)
            or (path == FORUM_PATH + "/tags" and not keys)
            or (path == FORUM_PATH + "/messages" and keys <= {"not_read"})
            or (path == FORUM_PATH + "/user/favorites" and keys <= {"length", "prefetch_length"})
            or (path == FORUM_PATH + "/users/subscriptions" and keys <= {"length", "prefetch_length"})
            or (path == FORUM_PATH + "/users/me/holes" and keys <= {"size", "order", "offset"})
            or (path == FORUM_PATH + "/users/me/floors" and keys <= {"offset", "size", "sort"})
            or (path == FORUM_PATH + "/floors/search" and keys <= {"search", "offset", "size"})
            or (THREAD_PATH.fullmatch(path) is not None and keys <= {"offset", "size"})
            or (path == DANKE_PATH + "/courses" and not keys)
            or (DANKE_GROUP_PATH.fullmatch(path) is not None and not keys)
            or (DANKE_COURSE_PATH.fullmatch(path) is not None and not keys)
            or (path == TIMETABLE_PATH and keys <= {"b", "building", "c", "p", "day"})
        )
    else:
        allowed = False
    if not allowed or (path == TIMETABLE_PATH and (headers or data is not None)):
        raise SourceError("invalid_input", "该请求不在复旦 WebVPN 的授权范围内。")
    timeout = 25000 if path == DANKE_PATH + "/courses" else 12000
    return await context.request.fetch(
        url, method=method, headers=headers, data=data, max_redirects=0, timeout=timeout,
    )


def validate_picture_path(path):
    if not isinstance(path, str) or not PICTURE_PATH.fullmatch(path):
        raise SourceError("invalid_input", "这不是茶楼图片的地址。")


async def picture(context, path):
    """Read one picture that a forum post shows. Nothing else on that site can be asked for."""
    validate_picture_path(path)
    url = IMAGE + path
    body = bytearray()
    async with context.request.stream_get(url, headers={"Accept": "image/*"}, timeout=15000) as response:
        if 300 <= response.status_code < 400:
            target = urljoin(url, response.headers.get("location", ""))
            if auth_url(target):
                raise SourceError("login_required", "WebVPN 会话已失效。")
            raise SourceError("request_failed", "WebVPN 返回了意外跳转。")
        if response.status_code != 200:
            raise SourceError("request_failed", f"茶楼图片请求失败（HTTP {response.status_code}）。")
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > PICTURE_MAX_BYTES:
                raise SourceError("unsupported", f"茶楼图片超过 {PICTURE_MAX_BYTES >> 20} MiB 上限，未读取。")
            body += chunk
    data = bytes(body)
    if data.lstrip().startswith(b"<") and auth_html(data.decode("utf-8", errors="replace")):
        raise SourceError("login_required", "WebVPN 会话已失效。")
    return data
