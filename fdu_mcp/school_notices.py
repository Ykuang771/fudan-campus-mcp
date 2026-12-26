"""Login-free notice aggregation across Fudan departments and schools (42 sources)."""
import re
from datetime import date, datetime
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel

from . import parsers as p

FILE_RE = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|7z|png|jpe?g|gif|mp4)(?:\?|$)", re.I)
FULL_DATE_RE = re.compile(r"(?<!\d)(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?(?!\d)")
YM_RE = re.compile(r"(?<!\d)(20\d{2})\s*[-/.年]\s*(\d{1,2})(?![\d\-/.])")
DAY_RE = re.compile(r"(?<!\d)(\d{1,2})(?!\d)")
DATE_ONLY_RE = re.compile(r"^[\s\d年月日\-/.:：]+$")
NAV_SKIP_RE = re.compile(r"^(更多|more|首页|上一页|下一页|尾页)", re.I)
BODY_SELECTORS = (
    ".wp_articlecontent", ".v_news_content", "#vsb_content", ".article-content",
    ".article_content", ".content-con", ".TRS_Editor", ".entry-content",
    "article", ".article", ".content", "#content",
)


class NoticeSource(BaseModel):
    id: str
    name: str
    group: str
    url: str


class NoticeItem(BaseModel):
    title: str
    date: str | None = None
    url: str


class Attachment(BaseModel):
    name: str
    url: str


class ListResult(BaseModel):
    status: p.Status
    message: str
    source: str = "复旦大学各部门与院系通知"
    fetched_at: datetime | None = None
    matched_source: NoticeSource | None = None
    sources: list[NoticeSource] | None = None
    items: list[NoticeItem] | None = None


class DetailResult(BaseModel):
    status: p.Status
    message: str
    source: str = "复旦大学官网通知正文"
    fetched_at: datetime | None = None
    url: str | None = None
    title: str | None = None
    date: str | None = None
    text: str | None = None
    attachments: list[Attachment] | None = None


def _src(sid: str, name: str, url: str, group: str) -> NoticeSource:
    return NoticeSource(id=sid, name=name, group=group, url=url)


SOURCES: tuple[NoticeSource, ...] = (
    # 学校部门
    _src("jwc", "教务处", "https://jwc.fudan.edu.cn/9397/list.htm", "学校部门"),
    _src("gs", "研究生院", "https://gs.fudan.edu.cn/tzgg/list.htm", "学校部门"),
    _src("fao", "国际合作与交流处", "https://fao.fudan.edu.cn/15884/list.htm", "学校部门"),
    _src("xianghui", "相辉学堂", "https://xianghui.fudan.edu.cn/cate/81", "学校部门"),
    _src("cec", "英语教学部", "https://cec.fudan.edu.cn/23080/list.htm", "学校部门"),
    _src("fdty", "体育教学部", "https://fdty.fudan.edu.cn/29222/list.htm", "学校部门"),
    _src("bwc", "保卫处", "https://baoweichu.fudan.edu.cn/6707/list.htm", "学校部门"),
    _src("zwc", "总务处", "https://zongwuchu.fudan.edu.cn/16531/list.htm", "学校部门"),
    _src("cwc", "财务处", "https://cwc.fudan.edu.cn/12185/list.htm", "学校部门"),
    _src("ices", "国际文化交流学院", "https://ices.fudan.edu.cn/6758/list.htm", "学校部门"),
    # 院系
    _src("fit", "未来信息创新学院", "https://fit.fudan.edu.cn/Data/List/event", "院系"),
    _src("ai", "计算与智能创新学院", "https://ai.fudan.edu.cn/24257/list.htm", "院系"),
    _src("icmne", "集成电路与微纳电子创新学院", "https://icmne.fudan.edu.cn/tzgg/list.htm", "院系"),
    _src("bme", "生物医学工程与技术创新学院", "https://bme-college.fudan.edu.cn/tzgg/list.htm", "院系"),
    _src("ciram", "智能机器人与先进制造创新学院", "https://ciram.fudan.edu.cn/tzgg/list.htm", "院系"),
    _src("icome", "智能材料与未来能源创新学院", "https://icome.fudan.edu.cn/49262/list.htm", "院系"),
    _src("sds", "大数据学院", "https://sds.fudan.edu.cn/zytz/list.htm", "院系"),
    _src("math", "数学科学学院", "https://math.fudan.edu.cn/30286/list.htm", "院系"),
    _src("phys", "物理学系", "https://phys.fudan.edu.cn/7453/list.htm", "院系"),
    _src("chemistry", "化学系", "https://chemistry.fudan.edu.cn/45208/list.htm", "院系"),
    _src("polymer", "高分子科学系", "https://polymer.fudan.edu.cn/31394/list.htm", "院系"),
    _src("imp", "核科学与技术系", "https://imp.fudan.edu.cn/48897/list.htm", "院系"),
    _src("life", "生命科学学院", "https://life.fudan.edu.cn/28139/list.htm", "院系"),
    _src("environment", "环境科学与工程系", "https://environment.fudan.edu.cn/26493/list.htm", "院系"),
    _src("atmsci", "大气与海洋科学系", "https://atmsci.fudan.edu.cn/annoucement/list.htm", "院系"),
    _src("chinese", "中国语言文学系", "https://chinese.fudan.edu.cn/tzgg/list.htm", "院系"),
    _src("dfll", "外国语言文学学院", "https://dfll.fudan.edu.cn/27751/list.htm", "院系"),
    _src("xwxy", "新闻学院", "https://xwxy.fudan.edu.cn/ggl/list.htm", "院系"),
    _src("history", "历史学系", "https://history.fudan.edu.cn/xwzx/tzgg.htm", "院系"),
    _src("philosophy", "哲学学院", "https://philosophy.fudan.edu.cn/tzgg_20877/list.htm", "院系"),
    _src("sirpa", "国际关系与公共事务学院", "https://sirpa.fudan.edu.cn/35036/list.htm", "院系"),
    _src("som", "马克思主义学院", "https://som.fudan.edu.cn/15048/list.htm", "院系"),
    _src("law", "法学院", "https://law.fudan.edu.cn/28093/list.htm", "院系"),
    _src("econ", "经济学院", "https://econ.fudan.edu.cn/xwzx/tzgg.htm", "院系"),
    _src("fisf", "国际金融学院", "https://fisf.fudan.edu.cn/lists-notice.html", "院系"),
    _src("tourism", "旅游学系", "https://tourism.fudan.edu.cn/xwzx/tzgg.htm", "院系"),
    _src("chm", "文物与博物馆学系", "https://www.chm.fudan.edu.cn/tzgg/list.htm", "院系"),
    _src("basicmed", "基础医学院", "https://basicmed.fudan.edu.cn/30927/list.htm", "院系"),
    _src("sph", "公共卫生学院", "https://sph.fudan.edu.cn/ac/7", "院系"),
    _src("spfdu", "药学院", "https://spfdu.fudan.edu.cn/28477/list.htm", "院系"),
    _src("nursing", "护理学院", "https://nursing.fudan.edu.cn/tzgg/list.htm", "院系"),
    _src("sfms", "法医学与法庭科学学院", "https://sfms.fudan.edu.cn/51779/list.htm", "院系"),
)

SOURCE_HOSTS = frozenset(urlsplit(source.url).hostname for source in SOURCES)

ALIASES = {
    "国交处": "fao", "国际交流处": "fao", "研院": "gs", "经院": "econ", "计院": "ai",
    "计算机": "ai", "计算机学院": "ai", "未来信息": "fit", "信息学院": "fit",
    "大数据": "sds", "数院": "math", "物理": "phys", "化学": "chemistry",
    "新院": "xwxy", "外院": "dfll", "中文系": "chinese", "法院": "law",
    "历史": "history", "哲院": "philosophy", "国务": "sirpa", "体育部": "fdty",
    "英语部": "cec", "公卫": "sph", "药学": "spfdu", "护理": "nursing",
    "基医": "basicmed", "生科": "life", "环境": "environment", "微电子": "icmne",
    "集成电路": "icmne",
}


def find_source(query: str) -> NoticeSource | None:
    q = query.strip()
    if not q:
        return None
    mapped = ALIASES.get(q, q).lower()
    for s in SOURCES:
        if s.id == mapped or s.name == q:
            return s
    for s in SOURCES:
        if q in s.name or s.name in q:
            return s
    return None


def _clean(text: str | None) -> str:
    return " ".join((text or "").split())


def _source_host(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (
            parts.scheme == "https"
            and host in SOURCE_HOSTS
            and parts.netloc.lower() in (host, f"{host}:443")
        ):
            return host
    except ValueError:
        pass
    return None


def _source_link(base: str, href: str) -> str | None:
    try:
        url = urljoin(base, href.strip()).split("#", 1)[0]
    except ValueError:
        return None
    return url if _source_host(url) else None


async def _fetch_notice(client: httpx.AsyncClient, url: str) -> httpx.Response:
    source_host = _source_host(url)
    if source_host is None:
        raise p.SourceError("invalid_input", "仅支持来源清单中的 HTTPS 通知链接。")
    for _ in range(6):
        from .performance import measure
        with measure():
            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"}, follow_redirects=False)
        if not resp.has_redirect_location:
            return resp
        next_url = _source_link(str(resp.url), resp.headers["location"])
        if next_url is None or _source_host(next_url) != source_host:
            raise p.SourceError("request_failed", "通知网站跳转到了其他站点，已停止读取。")
        url = next_url
    raise p.SourceError("request_failed", "通知网站的重定向次数过多。")


def _valid_iso(year: int, month: int, day: int) -> str | None:
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def find_date(text: str) -> str | None:
    found: set[str] = set()
    for m in FULL_DATE_RE.finditer(text):
        iso = _valid_iso(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if iso:
            found.add(iso)
    if len(found) == 1:
        return next(iter(found))
    if len(found) > 1:
        return None
    ym = YM_RE.search(text)
    if ym:
        rest = text.replace(ym.group(0), " ", 1)
        day_m = DAY_RE.search(rest)
        if day_m:
            return _valid_iso(int(ym.group(1)), int(ym.group(2)), int(day_m.group(1)))
    return None


def parse_notice_list(html: str, page_url: str) -> list[NoticeItem]:
    soup = BeautifulSoup(html, "html.parser")
    base_no_hash = page_url.split("#")[0]
    found: dict[str, NoticeItem] = {}

    for a in soup.select("a[href]"):
        href = a.get("href")
        if not href or href.startswith("#") or href.lower().startswith("javascript:"):
            continue
        row = a.find_parent(["li", "tr", "article", "dd"]) or a.find_parent("div")
        if row is None or row.name in ("body", "html"):
            continue
        row_hrefs = {x.get("href") for x in row.select("a[href]") if x.get("href")}
        if len(row_hrefs) != 1:
            continue
        full = _source_link(page_url, href)
        if not full or full == base_no_hash or FILE_RE.search(urlsplit(full).path):
            continue
        title = _clean(a.get("title") or a.get_text(" ", strip=True))
        title = FULL_DATE_RE.sub("", title).strip()
        title = re.sub(r"^\d{1,2}\s+20\d{2}[-/.]\d{1,2}\s+", "", title).strip()
        if len(title) < 4 or NAV_SKIP_RE.match(title):
            continue
        row_text = _clean(row.get_text(" ", strip=True))
        dt = find_date(row_text.replace(title, " ")) or find_date(row_text)
        if not dt and row.parent is not None and row.parent.name not in ("body", "html"):
            parent_hrefs = {x.get("href") for x in row.parent.select("a[href]") if x.get("href")}
            if len(parent_hrefs) == 1:
                p_text = _clean(row.parent.get_text(" ", strip=True))
                dt = find_date(p_text.replace(title, " ")) or find_date(p_text)
        if not dt:
            continue
        if full not in found:
            found[full] = NoticeItem(title=title, date=dt, url=full)

    items = list(found.values())
    items.sort(key=lambda x: x.date or "", reverse=True)
    return items


def parse_notice_detail(html: str, page_url: str) -> DetailResult:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select("script, style, noscript, nav, header, footer"):
        tag.decompose()

    body_el = None
    for sel in BODY_SELECTORS:
        for cand in soup.select(sel):
            if len(_clean(cand.get_text(" ", strip=True))) > 30 or cand.select("[pdfsrc], iframe[src], embed[src], img"):
                body_el = cand
                break
        if body_el is not None:
            break
    if body_el is None:
        body_el = soup.body or soup

    attachments: list[Attachment] = []
    seen_att: set[str] = set()

    def add_att(raw_url: str | None, name: str):
        if not raw_url:
            return
        full = _source_link(page_url, raw_url)
        if full and _source_host(full) == _source_host(page_url) and FILE_RE.search(urlsplit(full).path) and full not in seen_att:
            seen_att.add(full)
            label = _clean(name) or urlsplit(full).path.rsplit("/", 1)[-1] or "附件"
            attachments.append(Attachment(name=label, url=full))

    for a in body_el.select("a[href]"):
        add_att(a.get("href"), a.get_text(" ", strip=True))
    for el in body_el.select("[pdfsrc], iframe[src], embed[src]"):
        add_att(el.get("pdfsrc") or el.get("src"), "")

    for br in body_el.find_all("br"):
        br.replace_with("\n")
    for blk in body_el.select("p, div, li, tr, h1, h2, h3, h4"):
        blk.append("\n")
    lines = [_clean(line) for line in body_el.get_text().splitlines()]
    text = "\n".join(line for line in lines if line)[:14000]

    title_el = soup.select_one(".arti_title, .article-title, .news_title, .view-title, h1")
    title = _clean(title_el.get_text(" ", strip=True)) if title_el else None
    if not title and soup.title and soup.title.string:
        title = re.sub(r"\s*[-|_].*$", "", _clean(soup.title.string))

    meta_el = soup.select_one(".arti_metas, .article-info, .info, .time, .date, .news_meta")
    dt = find_date(_clean(meta_el.get_text(" ", strip=True))) if meta_el else None
    if not dt:
        dt = find_date(text[:500])

    return DetailResult(
        status="ok" if text else "empty",
        message="已读取通知正文。" if text else "页面未提取到正文内容。",
        source=page_url,
        fetched_at=datetime.now(p.TZ),
        url=page_url,
        title=title or None,
        date=dt,
        text=text,
        attachments=attachments or None,
    )


async def query_list(source: str | None = None, keyword: str | None = None, limit: int = 15) -> ListResult:
    if source is None:
        return ListResult(
            status="ok",
            message=f"共内置 {len(SOURCES)} 个复旦部门与院系通知来源，请传入 source（ID 或名称）查询。",
            fetched_at=datetime.now(p.TZ),
            sources=list(SOURCES),
        )
    if not source.strip():
        return ListResult(status="invalid_input", message="请提供有效的部门/院系名称或 ID。")
    matched = find_source(source)
    if matched is None:
        return ListResult(
            status="invalid_input",
            message=f"未找到通知来源「{source}」。不传 source 可查看全部 {len(SOURCES)} 个支持来源。",
            sources=list(SOURCES),
        )
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=15.0) as client:
            resp = await _fetch_notice(client, matched.url)
        if not resp.is_success:
            return ListResult(
                status="request_failed",
                message=f"{matched.name}官网返回 HTTP {resp.status_code}（部分站点可能限校园网访问）。",
                matched_source=matched,
            )
        items = parse_notice_list(resp.text, str(resp.url))
        if keyword and keyword.strip():
            kw = keyword.strip().lower()
            items = [it for it in items if kw in it.title.lower()]
        items = items[:limit]
        return ListResult(
            status="ok" if items else "empty",
            message=f"已读取 {matched.name} 通知（{len(items)} 条）。" if items else f"{matched.name} 暂无匹配通知。",
            source=matched.url,
            fetched_at=datetime.now(p.TZ),
            matched_source=matched,
            items=items,
        )
    except p.SourceError as error:
        return ListResult(status=error.status, message=str(error), matched_source=matched)
    except (httpx.HTTPError, OSError, ValueError):
        return ListResult(status="request_failed", message=f"{matched.name}官网连接失败或超时。", matched_source=matched)


async def query_detail(url: str) -> DetailResult:
    from . import notices

    cleaned = url.strip()
    if notices.public_url(cleaned) is not None and notices.ARTICLE_PATH.fullmatch(urlsplit(cleaned).path):
        article = await notices.detail(cleaned)
        return DetailResult(
            status=article.status,
            message=article.message,
            source=article.source,
            fetched_at=article.fetched_at,
            url=article.source_url,
            title=article.title,
            date=article.date.isoformat() if article.date else None,
            text=article.body,
            attachments=[Attachment(name=a.title, url=a.url) for a in article.attachments]
            if article.attachments else None,
        )
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=15.0) as client:
            resp = await _fetch_notice(client, cleaned)
        if not resp.is_success:
            return DetailResult(status="request_failed", message=f"通知页面返回 HTTP {resp.status_code}。")
        return parse_notice_detail(resp.text, str(resp.url))
    except p.SourceError as error:
        return DetailResult(status=error.status, message=str(error))
    except (httpx.HTTPError, OSError, ValueError):
        return DetailResult(status="request_failed", message="通知正文连接失败或超时。")
