import smtplib
import socket
import unittest
from unittest.mock import patch

import httpx

from fdu_mcp import __main__ as main_mod
from fdu_mcp import credentials, parsers as p, student_mail


def _fake_addrinfo(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (ip, 443))]


class SendMailTest(unittest.IsolatedAsyncioTestCase):
    async def test_send_proceeds_without_confirm_gate(self):
        attachment = student_mail.OpenAIFile(
            download_url="https://files.example.com/a.pdf",
            file_id="file_1",
            file_name="a.pdf",
            mime_type="application/pdf",
        )
        expected = student_mail.SendResult(status="ok", message="sent")
        with patch.object(student_mail, "submit", return_value=expected) as submit, patch.object(
            student_mail, "fetch_attachments", return_value=[("a.pdf", "application/pdf", b"%PDF-")]
        ) as fetch:
            result = await student_mail.send(
                ["recipient@example.invalid"], [], "Test", "Body", attachments=[attachment]
            )
        self.assertEqual(result.status, "ok")
        fetch.assert_awaited_once_with([attachment])
        submit.assert_called_once()

    def test_smtp_uses_configured_from_and_reports_partial_acceptance(self):
        with patch.object(student_mail, "mail_credential", return_value=credentials.Credential(
            "fictional@m.fudan.edu.cn", "fictional",
        )), patch.object(student_mail.smtplib, "SMTP_SSL") as smtp:
            client = smtp.return_value
            client.send_message.return_value = {"copy@example.invalid": (550, b"fixture")}
            result = student_mail.submit(["recipient@example.invalid"], ["copy@example.invalid"], "测试", "正文")
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.accepted_recipients, ["recipient@example.invalid"])
        self.assertEqual(result.rejected_recipients, ["copy@example.invalid"])
        self.assertEqual(str(client.send_message.call_args.args[0]["From"]), "fictional@m.fudan.edu.cn")
        self.assertIsNone(result.attachment_count)
        client.send_message.assert_called_once()

    def test_smtp_attaches_raw_bytes_and_metadata(self):
        payload = b"%PDF-1.4\nhello"
        with patch.object(student_mail, "mail_credential", return_value=credentials.Credential(
            "fictional@m.fudan.edu.cn", "fictional",
        )), patch.object(student_mail.smtplib, "SMTP_SSL") as smtp:
            client = smtp.return_value
            client.send_message.return_value = {}
            result = student_mail.submit(
                ["recipient@example.invalid"],
                [],
                "带附件测试",
                "正文",
                [("报告.pdf", "application", "pdf", payload)],
            )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.attachment_count, 1)
        sent_msg = client.send_message.call_args.args[0]
        self.assertEqual(sent_msg.get_content_type(), "multipart/mixed")
        attachments = list(sent_msg.iter_attachments())
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0].get_filename(), "报告.pdf")
        self.assertEqual(attachments[0].get_content_type(), "application/pdf")
        self.assertEqual(attachments[0].get_payload(decode=True), payload)

    def test_connection_drop_during_send_is_unknown_and_never_retried(self):
        with patch.object(student_mail, "mail_credential", return_value=credentials.Credential(
            "fictional@m.fudan.edu.cn", "fictional",
        )), patch.object(student_mail.smtplib, "SMTP_SSL") as smtp:
            smtp.return_value.send_message.side_effect = smtplib.SMTPServerDisconnected("fixture")
            result = student_mail.submit(["recipient@example.invalid"], [], "测试", "正文")
        self.assertEqual(result.status, "delivery_unknown")
        smtp.return_value.send_message.assert_called_once()

    def test_openai_file_schema_and_tool_meta(self):
        schema = student_mail.OpenAIFile.model_json_schema()
        self.assertEqual(
            set(schema["properties"].keys()),
            {"download_url", "file_id", "mime_type", "file_name"},
        )
        for prop in schema["properties"].values():
            self.assertEqual(prop.get("type"), "string")
        self.assertEqual(sorted(schema["required"]), ["download_url", "file_id"])

        coerced = student_mail.OpenAIFile(
            download_url="https://files.example.com/1",
            file_id="file_abc",
            mime_type=None,
            file_name=None,
        )
        self.assertEqual(coerced.mime_type, "")
        self.assertEqual(coerced.file_name, "")

        tool = main_mod.server._tool_manager.get_tool("fudan_student_mail_send")
        self.assertIsNotNone(tool)
        self.assertEqual(tool.meta, {"openai/fileParams": ["attachments"]})
        attachments_schema = tool.parameters["properties"]["attachments"]
        self.assertEqual(attachments_schema.get("type"), "array")
        self.assertNotIn("attachments", tool.parameters.get("required", []))

    def test_sanitize_filename_and_resolve_mime(self):
        self.assertEqual(student_mail.sanitize_filename("../../evil\r\nname.pdf", "file_1"), "evilname.pdf")
        self.assertEqual(student_mail.sanitize_filename(r"C:\tmp\paper.docx", "file_1"), "paper.docx")
        self.assertEqual(student_mail.sanitize_filename("", "file_1"), "file_1")
        self.assertEqual(student_mail.resolve_mime_type("Application/PDF; charset=binary", "a.bin"), ("application", "pdf"))
        self.assertEqual(student_mail.resolve_mime_type("not-a-mime", "report.pdf"), ("application", "pdf"))
        self.assertEqual(student_mail.resolve_mime_type("", "unknown.ext12345"), ("application", "octet-stream"))

    def test_validate_download_url_blocks_unsafe_targets(self):
        for bad in (
            "http://example.com/file.pdf",
            "https://user:pass@example.com/file.pdf",
            "https://localhost/file.pdf",
            "https://service.local/file.pdf",
        ):
            with self.assertRaises(p.SourceError):
                student_mail.validate_download_url(bad)

        with patch.object(student_mail.socket, "getaddrinfo", return_value=_fake_addrinfo("127.0.0.1")):
            with self.assertRaises(p.SourceError):
                student_mail.validate_download_url("https://example.com/file.pdf")

        with patch.object(student_mail.socket, "getaddrinfo", return_value=_fake_addrinfo("169.254.169.254")):
            with self.assertRaises(p.SourceError):
                student_mail.validate_download_url("https://example.com/file.pdf")

        with patch.object(student_mail.socket, "getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")):
            self.assertEqual(
                student_mail.validate_download_url("https://example.com/file.pdf"),
                "https://example.com/file.pdf",
            )

    async def test_download_attachment_streams_and_validates_redirects(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((
                request.url.host,
                request.headers.get("Host"),
                request.headers.get("Accept-Encoding"),
                request.extensions.get("sni_hostname"),
            ))
            if request.headers.get("Host") == "start.example.com":
                return httpx.Response(302, headers={"Location": "https://cdn.example.com/doc.pdf"})
            if request.headers.get("Host") == "cdn.example.com":
                return httpx.Response(200, stream=httpx.ByteStream(b"PDFDATA"), headers={"Content-Length": "7"})
            return httpx.Response(404)

        def fake_dns(host, port, type=0):
            ip = "93.184.216.34" if host == "start.example.com" else "93.184.216.35"
            return _fake_addrinfo(ip)

        transport = httpx.MockTransport(handler)
        item = student_mail.OpenAIFile(
            download_url="https://start.example.com/file",
            file_id="file_123",
            file_name="doc.pdf",
            mime_type="application/pdf",
        )
        with patch.object(student_mail.socket, "getaddrinfo", side_effect=fake_dns):
            async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
                result = await student_mail.download_attachment(client, item, 1024)
        self.assertEqual(result, ("doc.pdf", "application", "pdf", b"PDFDATA"))
        self.assertEqual(
            seen,
            [
                ("93.184.216.34", "start.example.com", "identity", "start.example.com"),
                ("93.184.216.35", "cdn.example.com", "identity", "cdn.example.com"),
            ],
        )

    async def test_download_attachment_isolates_same_ip_hosts_and_cookies(self):
        seen = []
        created_clients = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((
                request.url.host,
                request.headers.get("Host"),
                request.headers.get("Cookie"),
                request.headers.get("Connection"),
                request.extensions.get("sni_hostname"),
            ))
            if request.headers.get("Host") == "a.example.com":
                return httpx.Response(
                    302,
                    headers={
                        "Location": "https://b.example.com/file.pdf",
                        "Set-Cookie": "session=secret_from_a; Path=/",
                    },
                )
            return httpx.Response(200, stream=httpx.ByteStream(b"OKDATA"))

        real_async_client = httpx.AsyncClient
        transport = httpx.MockTransport(handler)

        def make_client(**kwargs):
            client = real_async_client(transport=transport, **kwargs)
            created_clients.append(client)
            return client

        item = student_mail.OpenAIFile(
            download_url="https://a.example.com/start",
            file_id="file_iso",
            file_name="file.pdf",
            mime_type="application/pdf",
        )
        with patch.object(
            student_mail.socket, "getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")
        ), patch.object(student_mail.httpx, "AsyncClient", side_effect=make_client):
            result = await student_mail.fetch_attachments([item])

        self.assertEqual(result, [("file.pdf", "application", "pdf", b"OKDATA")])
        self.assertEqual(len(created_clients), 2)
        self.assertIsNot(created_clients[0], created_clients[1])
        self.assertEqual(
            seen,
            [
                ("93.184.216.34", "a.example.com", None, "close", "a.example.com"),
                ("93.184.216.34", "b.example.com", None, "close", "b.example.com"),
            ],
        )

    async def test_download_attachment_rejects_non_identity_encoding(self):
        import gzip

        compressed = gzip.compress(b"A" * 1024)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=compressed, headers={"Content-Encoding": "gzip"})

        transport = httpx.MockTransport(handler)
        item = student_mail.OpenAIFile(download_url="https://cdn.example.com/bomb.bin", file_id="file_bomb")
        with patch.object(student_mail.socket, "getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")):
            async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
                with self.assertRaises(p.SourceError) as ctx:
                    await student_mail.download_attachment(client, item, 1024 * 1024)
        self.assertEqual(ctx.exception.status, "invalid_input")

    async def test_download_attachment_blocks_redirect_to_private_ip(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "https://internal.example.com/secret"})

        def fake_dns(host, port, type=0):
            return _fake_addrinfo("10.0.0.5" if host == "internal.example.com" else "93.184.216.34")

        transport = httpx.MockTransport(handler)
        item = student_mail.OpenAIFile(download_url="https://start.example.com/file", file_id="file_123")
        with patch.object(student_mail.socket, "getaddrinfo", side_effect=fake_dns):
            async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
                with self.assertRaises(p.SourceError) as ctx:
                    await student_mail.download_attachment(client, item, 1024)
        self.assertEqual(ctx.exception.status, "invalid_input")

    async def test_download_attachment_enforces_size_limit(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=httpx.ByteStream(b"x" * 20))

        transport = httpx.MockTransport(handler)
        item = student_mail.OpenAIFile(download_url="https://cdn.example.com/big.bin", file_id="file_big")
        with patch.object(student_mail.socket, "getaddrinfo", return_value=_fake_addrinfo("93.184.216.34")):
            async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
                with self.assertRaises(p.SourceError) as ctx:
                    await student_mail.download_attachment(client, item, 10)
        self.assertEqual(ctx.exception.status, "invalid_input")

    async def test_send_returns_request_failed_on_download_error_without_leaking_url(self):
        secret_url = "https://files.example.com/secret?token=supersecret"
        item = student_mail.OpenAIFile(download_url=secret_url, file_id="file_1", file_name="a.pdf")
        with patch.object(
            student_mail, "fetch_attachments", side_effect=httpx.ConnectTimeout("timeout")
        ), patch.object(student_mail, "submit") as submit:
            result = await student_mail.send(["recipient@example.invalid"], [], "Test", "Body", True, [item])
        self.assertEqual(result.status, "request_failed")
        self.assertNotIn("supersecret", result.message)
        submit.assert_not_called()
