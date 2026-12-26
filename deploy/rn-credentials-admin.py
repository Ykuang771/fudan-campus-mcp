#!/usr/bin/python3
"""Admin-only provisioning for the host-encrypted RN UIS credential."""

import base64
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

STATE = Path("/var/lib/fudan-mcp-secrets")
ENCRYPTED = STATE / "fudan-uis.cred"
OTP_ENCRYPTED = STATE / "fudan-uis-otp.cred"
CACHE_MARKER = "Signature: 8a477f597d28d172789f06886806bc55\n"


def provision(name):
    payload = json.loads(sys.stdin.buffer.read(4097))
    if set(payload) != {"username", "password"}:
        raise ValueError
    for key, limit in (("username", 100), ("password", 512)):
        value = payload[key]
        if not isinstance(value, str) or not 1 <= len(value) <= limit:
            raise ValueError
    if name == "fudan-forum":
        payload["revision"] = secrets.token_hex(16)
    seal(name, payload)


def seal(name, payload):
    STATE.mkdir(mode=0o700, exist_ok=True)
    (STATE / "CACHEDIR.TAG").write_text(CACHE_MARKER, encoding="utf-8")
    with tempfile.TemporaryDirectory(dir=STATE) as directory:
        output = Path(directory) / f"{name}.cred"
        subprocess.run(
            ["/usr/bin/systemd-creds", "--with-key=host", f"--name={name}", "encrypt", "-", str(output)],
            input=json.dumps(payload).encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=True, timeout=15,
        )
        output.chmod(0o600)
        output.replace(STATE / f"{name}.cred")


def provision_otp():
    payload = json.loads(sys.stdin.buffer.read(4097))
    if set(payload) not in ({"secret"}, {"username", "secret"}) or not isinstance(payload["secret"], str):
        raise ValueError
    seed = "".join(payload["secret"].split()).replace("-", "").upper().rstrip("=")
    if not seed or len(seed) > 256 or not base64.b32decode(seed + "=" * (-len(seed) % 8)):
        raise ValueError
    existing = subprocess.run(
        ["/usr/bin/systemd-creds", "--name=fudan-uis", "decrypt", str(ENCRYPTED), "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=8,
    )
    account = json.loads(existing.stdout)["username"]
    if "username" in payload and payload["username"] != account:
        raise ValueError
    seal("fudan-uis-otp", {"username": account, "secret": seed})


def main():
    if os.geteuid() != 0 or len(sys.argv) != 2:
        raise SystemExit(64)
    os.umask(0o077)
    if sys.argv[1] == "store":
        provision("fudan-uis")
        print("RN 登录资料已加密保存。")
    elif sys.argv[1] == "remove":
        ENCRYPTED.unlink(missing_ok=True)
        OTP_ENCRYPTED.unlink(missing_ok=True)
        print("RN 托管资料已移除。")
    elif sys.argv[1] == "store-otp":
        provision_otp()
        print("RN UIS 动态口令种子已加密保存。")
    elif sys.argv[1] == "remove-otp":
        OTP_ENCRYPTED.unlink(missing_ok=True)
        print("RN 托管动态口令种子已移除。")
    elif sys.argv[1] == "store-forum":
        provision("fudan-forum")
        print("RN 茶楼登录资料已加密保存。")
    elif sys.argv[1] == "remove-forum":
        (STATE / "fudan-forum.cred").unlink(missing_ok=True)
        print("RN 茶楼托管资料已移除。")
    else:
        raise SystemExit(64)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print("RN 凭据操作失败。", file=sys.stderr)
        raise SystemExit(1) from None
