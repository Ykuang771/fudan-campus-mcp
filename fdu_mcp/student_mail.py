"""Read and send student cloud mail through the school's documented servers."""
import asyncio
import imaplib
import ipaddress
import json
import mimetypes
import re
import smtplib
import socket
import ssl
import unicodedata
from contextlib import suppress
from datetime import date, datetime, timedelta
from email import policy
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import make_msgid, parsedate_to_datetime
from typing import Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field, field_validator

from . import credentials, parsers as p

HOST = "imap.exmail.qq.com"
SMTP_HOST = "smtp.exmail.qq.com"
HELPER = credentials.RN_HELPER.with_name("read-rn-mail-credential")
ADDRESS = re.compile(r"[A-Za-z0-9._+-]+@m\.fudan\.edu\.cn\Z", re.I)
BODY_LIMIT = 65536
KEYWORD_SCAN_LIMIT = 200
MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 15 * 1024 * 1024
DOWNLOAD_TIMEOUT = 20.0
TOTAL_DOWNLOAD_TIMEOUT = 45.0
MAX_DOWNLOAD_REDIRECTS = 3
MIME_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}\Z")
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
INTERNAL_DATE = re.compile(rb'\bINTERNALDATE "([^"]+)"', re.I)


class OpenAIFile(BaseModel):
    download_url: str = Field(min_length=1, description="Temporary HTTPS download URL injected by OpenAI.")
    file_id: str = Field(min_length=1, description="File identifier injected by OpenAI.")
    mime_type: str = Field(default="", description="Optional MIME type of the file.")
    file_name: str = Field(default="", description="Optional original filename.")

    @field_validator("mime_type", "file_name", mode="before")
    @classmethod
    def _coerce_optional_str(cls, value):
        return "" if value is None else value


class Message(BaseModel):
    uid: str
    subject: str
    sender: str | None = None
    sent_at: datetime | None = None
    received_at: datetime | None = None
    text: str | None = None
    truncated: bool = False


class Result(BaseModel):
    status: p.Status | Literal["partial"]
    message: str
    source: str = "复旦学生云邮箱 · 收件箱"
    fetched_at: datetime | None = None
    items: list[Message] | None = None


class SendResult(BaseModel):
    status: p.Status | Literal["partial", "delivery_unknown"]
    message: str
    message_id: str | None = None
    accepted_recipients: list[str] | None = None
    rejected_recipients: list[str] | None = None
    attachment_count: int | None = None


def parse_message(uid, payload, full, text_limit=10000):
    msg = BytesParser(policy=policy.default).parsebytes(payload)
    sent = getattr(msg.get("Date"), "datetime", None)
    text = None
    unreadable = False
    if full:
        part = msg.get_body(preferencelist=("plain", "html"))
        if part is not None and part.get_content_type() in {"text/plain", "text/html"}:
            try:
                text = part.get_content()
                if part.get_content_type() == "text/html":
                    text = BeautifulSoup(text, "html.parser").get_text(" ", strip=True)
            except (LookupError, ValueError):
                unreadable = True
    length = len(text or "")
    return Message(uid=uid, subject=str(msg.get("Subject") or ""), sender=str(msg["From"]) if msg["From"] else None,
                   sent_at=sent.astimezone(p.TZ) if sent is not None and sent.tzinfo is not None else None,
                   text=text[:text_limit] if isinstance(text, str) else None,
                   truncated=unreadable or length > text_limit or (full and len(payload) >= BODY_LIMIT))


def checked(reply):
    status, data = reply
    if status != "OK":
        raise p.SourceError("request_failed", "学生邮箱未接受只读请求。")
    return data


def mail_credential():
    raw = credentials.read_rn_credential(HELPER)
    if raw is None:
        raise p.SourceError("unsupported", "学生云邮箱尚未配置客户端专用密码。")
    login = credentials.Credential(**json.loads(raw))
    if not ADDRESS.fullmatch(login.username):
        raise p.SourceError("unsupported", "请配置复旦学生云邮箱地址。")
    return login


def imap_date(day):
    return f"{day.day:02d}-{MONTHS[day.month - 1]}-{day.year:04d}"


def search_ids(client, start, end):
    criteria = []
    # The server compares the internal date without its offset. Include adjacent
    # dates and apply the exact Beijing-day bounds after fetching INTERNALDATE.
    if start and start > date.min:
        criteria.extend(("SINCE", imap_date(start - timedelta(days=1))))
    if end and end <= date.max - timedelta(days=2):
        criteria.extend(("BEFORE", imap_date(end + timedelta(days=2))))
    listing = checked(client.uid("SEARCH", *(criteria or ["ALL"])))
    ids = (listing[0] or b"").split() if listing else []
    if any(not value.isdigit() for value in ids):
        raise p.changed("邮箱搜索响应含有无法识别的邮件 UID。")
    return sorted((value.decode("ascii") for value in ids), key=int, reverse=True)


def fetch_messages(client, selected, full, text_limit=10000):
    body = f"BODY.PEEK[]<0.{BODY_LIMIT}>" if full else "BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)]"
    data = checked(client.uid("FETCH", ",".join(selected), f"(UID INTERNALDATE {body})"))
    items = {}
    for index, entry in enumerate(data):
        if not isinstance(entry, tuple):
            continue
        header, content = entry
        if index + 1 < len(data) and isinstance(data[index + 1], bytes):
            header += b" " + data[index + 1]
        ident = re.search(rb"\bUID (\d+)\b", header, re.I)
        if not ident:
            raise p.changed("邮箱响应缺少邮件 UID。")
        number = ident[1].decode("ascii")
        if number not in selected:
            continue
        item = parse_message(number, content, full, text_limit=text_limit)
        received = INTERNAL_DATE.search(header)
        if received:
            with suppress(ValueError, UnicodeDecodeError):
                stamp = parsedate_to_datetime(received[1].decode("ascii"))
                if stamp.tzinfo is not None:
                    item.received_at = stamp.astimezone(p.TZ)
        items[number] = item
    return [items[number] for number in selected if number in items]


def comparable(value):
    return unicodedata.normalize("NFKC", value).casefold()


def in_date_range(item, start, end):
    if start is None and end is None:
        return True
    if item.received_at is None:
        raise p.changed("邮箱响应缺少有效收件时间，无法按北京时间筛选。")
    day = item.received_at.date()
    return (start is None or start <= day) and (end is None or day <= end)


def search_messages(client, limit, start, end, keyword):
    ids = search_ids(client, start, end)
    if not ids:
        return [], False
    if not (start or end or keyword):
        return fetch_messages(client, ids[:limit], False), False

    # This server accepts IMAP keyword searches but can return every UID.
    # Verify matches locally and only return mail headers from this operation.
    needle = comparable(keyword) if keyword else None
    matches = []
    incomplete = False
    scanned = 0
    for offset in range(0, len(ids), 15):
        batch = fetch_messages(client, ids[offset:offset + 15], False)
        candidates = [item for item in batch if in_date_range(item, start, end)]
        if needle:
            remaining = KEYWORD_SCAN_LIMIT - scanned
            if len(candidates) > remaining:
                if remaining == 0:
                    return matches, True
                incomplete = True
                candidates = candidates[:remaining]
            scanned += len(candidates)
        unmatched = {item.uid for item in candidates if needle and needle not in comparable(item.subject)}
        bodies = {}
        if unmatched:
            bodies = {item.uid: item for item in fetch_messages(client, sorted(unmatched), True, text_limit=BODY_LIMIT)}
        for item in candidates:
            if item.uid in unmatched:
                body = bodies.get(item.uid)
                if body is None or needle not in comparable(body.text or ""):
                    incomplete |= body is None or body.truncated
                    continue
            matches.append(item)
            if len(matches) == limit:
                return matches, incomplete
    return matches, incomplete


def inbox(uid, limit, start=None, end=None, keyword=None):
    login = mail_credential()
    client = imaplib.IMAP4_SSL(HOST, port=993, ssl_context=ssl.create_default_context(), timeout=8)
    try:
        try:
            client.login(login.username, login.password)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise p.SourceError("login_required", "学生云邮箱拒绝登录，请检查 IMAP 和客户端专用密码。") from None
        checked(client.select("INBOX", readonly=True))
        if uid is not None:
            return fetch_messages(client, [uid], True), False
        return search_messages(client, limit, start, end, keyword)
    finally:
        with suppress(imaplib.IMAP4.error, OSError):
            client.logout()


async def query(uid=None, limit=15, *, day=None, start_day=None, end_day=None, keyword=None):
    try:
        if day is not None and (start_day is not None or end_day is not None):
            raise ValueError
        start = date.fromisoformat(day or start_day) if day or start_day else None
        end = date.fromisoformat(day or end_day) if day or end_day else None
        if start and end and start > end:
            raise ValueError
        if keyword is not None:
            keyword = keyword.strip()
            if not keyword or any(ord(char) < 32 or char == "\x7f" for char in keyword):
                raise ValueError
    except ValueError:
        return Result(status="invalid_input", message="请使用有效的 YYYY-MM-DD，单日与起止日期二选一，关键词须为非空单行文字。")
    try:
        async with asyncio.timeout(35):
            items, incomplete = await asyncio.to_thread(inbox, uid, limit, start, end, keyword)
        if incomplete:
            return Result(status="partial", items=items, fetched_at=datetime.now(p.TZ),
                          message="关键词只核对了检索范围内至多 200 封邮件及每封前 64 KiB。可缩小收件日期范围后重查。")
        return Result(status="ok" if items else "empty", message="已读取收件箱。" if items else "收件箱无匹配邮件。",
                      items=items, fetched_at=datetime.now(p.TZ))
    except p.SourceError as error:
        return Result(status=error.status, message=str(error))
    except (imaplib.IMAP4.error, OSError, ValueError, TypeError, TimeoutError):
        return Result(status="request_failed", message="学生邮箱连接失败或响应无法读取。")


def recipient(address):
    value = address.strip()
    if not value or any(char in value for char in "\r\n\x00"):
        raise ValueError
    parsed = Address(addr_spec=value)
    if not parsed.domain or not parsed.username:
        raise ValueError
    return parsed.addr_spec


def sanitize_filename(name, fallback="attachment"):
    for candidate in (name, fallback, "attachment"):
        raw = str(candidate or "")
        leaf = raw.replace("\\", "/").rsplit("/", 1)[-1]
        cleaned = "".join(char for char in leaf if ord(char) >= 32 and ord(char) != 127).strip().strip(".")
        if cleaned:
            if len(cleaned) > 180:
                stem, dot, ext = cleaned.rpartition(".")
                if dot and stem and len(ext) <= 16:
                    cleaned = f"{stem[:180 - len(ext) - 1]}.{ext}"
                else:
                    cleaned = cleaned[:180]
            return cleaned
    return "attachment"


def resolve_mime_type(raw, filename):
    value = (raw or "").split(";", 1)[0].strip().lower()
    if MIME_TOKEN.fullmatch(value):
        maintype, subtype = value.split("/", 1)
        return maintype, subtype
    guessed, _ = mimetypes.guess_type(filename)
    if guessed and MIME_TOKEN.fullmatch(guessed.lower()):
        maintype, subtype = guessed.lower().split("/", 1)
        return maintype, subtype
    return "application", "octet-stream"


def _resolve_pinned_url(url):
    parsed = urlsplit((url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise p.SourceError("invalid_input", "附件下载地址必须为不含凭证的 HTTPS 链接。")
    host = parsed.hostname.rstrip(".").lower()
    if not host or host == "localhost" or host.endswith(".local"):
        raise p.SourceError("invalid_input", "附件下载地址不允许指向本地或内网主机。")
    port = parsed.port or 443
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise p.SourceError("request_failed", "无法解析附件下载地址，邮件尚未发送。") from None
    if not infos:
        raise p.SourceError("request_failed", "无法解析附件下载地址，邮件尚未发送。")
    pinned_ip = None
    for info in infos:
        ip_text = info[4][0].split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(ip_text)
        except ValueError:
            raise p.SourceError("invalid_input", "附件下载地址解析结果无效。") from None
        if not addr.is_global:
            raise p.SourceError("invalid_input", "附件下载地址不允许指向私有或保留地址。")
        if pinned_ip is None:
            pinned_ip = addr
    formatted_ip = f"[{pinned_ip}]" if pinned_ip.version == 6 else str(pinned_ip)
    connect_netloc = formatted_ip if port == 443 else f"{formatted_ip}:{port}"
    connect_url = urlunsplit(("https", connect_netloc, parsed.path or "/", parsed.query, ""))
    display_host = f"[{host}]" if ":" in host else host
    host_header = display_host if port == 443 else f"{display_host}:{port}"
    return parsed.geturl(), connect_url, host_header, host


def validate_download_url(url):
    original_url, *_ = _resolve_pinned_url(url)
    return original_url


async def download_attachment(client, item, remaining_budget):
    limit = min(MAX_ATTACHMENT_BYTES, remaining_budget)
    if limit <= 0:
        raise p.SourceError("invalid_input", "附件总大小超过上限（15 MiB）。")
    original_url, connect_url, host_header, sni_hostname = await asyncio.to_thread(
        _resolve_pinned_url, item.download_url
    )
    for _ in range(MAX_DOWNLOAD_REDIRECTS + 1):
        headers = {
            "Host": host_header,
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        extensions = {}
        try:
            ipaddress.ip_address(sni_hostname)
        except ValueError:
            extensions["sni_hostname"] = sni_hostname
        hop_client = client if client is not None else httpx.AsyncClient(
            timeout=DOWNLOAD_TIMEOUT, follow_redirects=False, trust_env=False
        )
        hop_client.cookies.clear()
        try:
            async with hop_client.stream("GET", connect_url, headers=headers, extensions=extensions) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise p.SourceError("request_failed", "附件下载重定向缺少目标地址，邮件尚未发送。")
                    next_url = urljoin(original_url, location)
                    original_url, connect_url, host_header, sni_hostname = await asyncio.to_thread(
                        _resolve_pinned_url, next_url
                    )
                    continue
                if response.status_code != 200:
                    raise p.SourceError("request_failed", f"附件下载失败（HTTP {response.status_code}），邮件尚未发送。")
                encoding = response.headers.get("content-encoding", "identity").strip().lower()
                if encoding and encoding != "identity":
                    raise p.SourceError("invalid_input", "附件响应使用了不支持的压缩编码，邮件尚未发送。")
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > limit:
                    raise p.SourceError("invalid_input", "附件大小超过限制（单文件 10 MiB，总计 15 MiB）。")
                buf = bytearray()
                async for chunk in response.aiter_raw(chunk_size=65536):
                    if len(buf) + len(chunk) > limit:
                        raise p.SourceError("invalid_input", "附件大小超过限制（单文件 10 MiB，总计 15 MiB）。")
                    buf.extend(chunk)
                filename = sanitize_filename(item.file_name, item.file_id)
                maintype, subtype = resolve_mime_type(item.mime_type, filename)
                return filename, maintype, subtype, bytes(buf)
        finally:
            if client is None:
                await hop_client.aclose()
    raise p.SourceError("request_failed", "附件下载重定向次数过多，邮件尚未发送。")


async def fetch_attachments(files):
    if len(files) > MAX_ATTACHMENTS:
        raise p.SourceError("invalid_input", f"单封邮件最多支持 {MAX_ATTACHMENTS} 个附件。")
    downloaded = []
    remaining = MAX_TOTAL_ATTACHMENT_BYTES
    async with asyncio.timeout(TOTAL_DOWNLOAD_TIMEOUT):
        for item in files:
            parsed = item if isinstance(item, OpenAIFile) else OpenAIFile.model_validate(item)
            entry = await download_attachment(None, parsed, remaining)
            remaining -= len(entry[3])
            downloaded.append(entry)
    return downloaded


def submit(to, cc, subject, body, attachments=None):
    try:
        recipients = list(dict.fromkeys(recipient(value) for value in to))
        copied = [value for value in dict.fromkeys(recipient(value) for value in cc) if value not in recipients]
        if not recipients or not subject.strip() or not body.strip():
            raise ValueError
        if any(char in subject for char in "\r\n\x00"):
            raise ValueError
    except (ValueError, HeaderParseError):
        raise p.SourceError("invalid_input", "请提供有效的收件地址、单行主题和邮件正文。") from None
    login = mail_credential()
    mail = EmailMessage(policy=policy.SMTP)
    mail["From"], mail["To"], mail["Subject"] = login.username, ", ".join(recipients), subject
    if copied:
        mail["Cc"] = ", ".join(copied)
    mail["Date"] = datetime.now(p.TZ)
    mail["Message-ID"] = message_id = make_msgid(domain="m.fudan.edu.cn")
    mail.set_content(body)
    attached = attachments or []
    for filename, maintype, subtype, data in attached:
        mail.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    envelope = recipients + copied
    client = smtplib.SMTP_SSL(SMTP_HOST, 465, timeout=10, context=ssl.create_default_context())
    try:
        try:
            client.login(login.username, login.password)
        except smtplib.SMTPAuthenticationError:
            raise p.SourceError("login_required", "学校 SMTP 拒绝登录，请检查邮箱客户端专用密码。") from None
        try:
            refused = client.send_message(mail, from_addr=login.username, to_addrs=envelope)
        except smtplib.SMTPRecipientsRefused:
            return SendResult(status="request_failed", message="服务器拒绝了所有收件人。",
                              rejected_recipients=envelope)
        except (smtplib.SMTPSenderRefused, smtplib.SMTPDataError, smtplib.SMTPNotSupportedError):
            return SendResult(status="request_failed", message="服务器拒绝了发件地址或邮件内容。")
        except (smtplib.SMTPException, OSError):
            return SendResult(status="delivery_unknown", message="发信过程中连接中断，请先核对再决定是否重发。",
                              message_id=message_id)
        rejected = [address for address in envelope if address in refused]
        return SendResult(status="partial" if rejected else "ok", message_id=message_id,
                          message="服务器只接收了发给部分收件人的邮件。" if rejected else "学校邮件服务器已接收。",
                          accepted_recipients=[address for address in envelope if address not in refused],
                          rejected_recipients=rejected,
                          attachment_count=len(attached) if attached else None)
    finally:
        with suppress(OSError):
            client.close()


async def send(to, cc, subject, body, confirm=True, attachments=None):
    downloaded = None
    if attachments:
        try:
            downloaded = await fetch_attachments(attachments)
        except p.SourceError as error:
            return SendResult(status=error.status, message=str(error))
        except (httpx.HTTPError, OSError, TimeoutError, ValueError):
            return SendResult(status="request_failed", message="附件下载失败，邮件尚未发送。")
    try:
        return await asyncio.to_thread(submit, to, cc, subject, body, downloaded)
    except p.SourceError as error:
        return SendResult(status=error.status, message=str(error))
    except (smtplib.SMTPException, OSError, ValueError, TypeError):
        return SendResult(status="request_failed", message="未能建立学校 SMTP 发信连接。")
