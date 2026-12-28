"""The WebVPN destinations used by this MCP. No caller-supplied hosts."""

import re
from urllib.parse import parse_qsl, urlsplit

from .browser import WEBVPN
from .parsers import SourceError

VPN_HOST = "webvpn.fudan.edu.cn"
FORUM = WEBVPN + "/https/77726476706e69737468656265737421f6f853892a7e6e546b0086a09d1b203a46/api"
FORUM_AUTH = WEBVPN + "/https/77726476706e69737468656265737421f1e2559469366c45760785a9d6562c38/api"
DANKE = WEBVPN + "/https/77726476706e69737468656265737421f4f64f97227e6e546b0086a09d1b203a73/api"
TIMETABLE = WEBVPN + "/http/77726476706e69737468656265737421a1a70fca737e39032e46df/"
FORUM_PATH = urlsplit(FORUM).path
AUTH_PATH = urlsplit(FORUM_AUTH).path
DANKE_PATH = urlsplit(DANKE).path
TIMETABLE_PATH = urlsplit(TIMETABLE).path
THREAD_PATH = re.compile(re.escape(FORUM_PATH) + r"/holes/[1-9][0-9]{0,18}/floors\Z")
DIVISION_HOLES_PATH = re.compile(re.escape(FORUM_PATH) + r"/divisions/[1-9][0-9]{0,18}/holes\Z")
DANKE_GROUP_PATH = re.compile(re.escape(DANKE_PATH) + r"/group/[1-9][0-9]{0,18}\Z")
DANKE_COURSE_PATH = re.compile(re.escape(DANKE_PATH) + r"/courses/[1-9][0-9]{0,18}(?:/reviews)?\Z")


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
