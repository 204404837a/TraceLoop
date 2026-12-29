"""Read-only evidence collection. An open port alone never proves readiness."""
from __future__ import annotations

import http.client
import json
import re
import socket
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path

import psutil

from startup import HOST


@dataclass(frozen=True)
class Probe:
    path: str
    field: str
    expected: str
    instance_header: bool = False


DEMO = Probe("/api/info", "service", "orders-api", True)
_MAX_RESPONSE = 64 * 1024


def project_probe(root: Path, module: str) -> Probe | None:
    """Only use an explicitly documented, read-only JSON check on the main port."""
    readme = root / "README.md"
    if not readme.is_file() or readme.is_symlink() or readme.stat().st_size > 512 * 1024:
        return None
    try:
        lines = readme.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return None
    found = set()
    for line in lines:
        if "只读" not in line or "HTTP 200" not in line:
            continue
        paths = re.findall(r"\bGET (/(?:[\w-]+/){0,8}(?:info|health|ready|readiness))(?=[\x60\s])",
                           line, re.ASCII)
        fields = re.findall(r'"(service|status)"\s*:\s*"([A-Za-z0-9_.-]{1,128})"', line)
        if len(paths) == len(fields) == 1 and len(paths[0]) <= 256:
            field, expected = fields[0]
            if (field, expected) in {("service", module), ("status", "UP")}:
                found.add(Probe(paths[0], field, expected, "X-TraceLoop-Instance" in line))
    return found.pop() if len(found) == 1 else None


def available(port: int) -> bool:
    with socket.socket() as sock:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind((HOST, port))
        except OSError:
            return False
        return True


def alternate(port: int) -> int:
    if port < 65535 and available(port + 1):
        return port + 1
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def _ipv4(address: str) -> str:
    ip = ip_address(address)
    return str(getattr(ip, "ipv4_mapped", None) or ip)


def listener(port: int, pid: int) -> str:
    """Check the kernel's binding table, including competing wildcard listeners."""
    try:
        listeners = [c for c in psutil.net_connections(kind="tcp") if c.status == psutil.CONN_LISTEN]
    except (psutil.Error, OSError):
        return "unknown"
    if any(c.pid == pid and not c.laddr for c in listeners):
        return "unknown"
    if any(c.pid == pid and c.laddr and not ip_address(_ipv4(c.laddr.ip)).is_loopback for c in listeners):
        return "exposed"
    owners = {c.pid for c in listeners if c.laddr and c.laddr.port == port and
              _ipv4(c.laddr.ip) in (HOST, "0.0.0.0", "::")}
    if not owners:
        return "waiting"
    if None in owners:
        return "unknown"
    return "owned" if owners == {pid} else "other"


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def response(port: int, probe: Probe, instance: str) -> tuple[bool, str]:
    """Direct HTTP, no proxy, redirects, cookies, credentials or response logging."""
    connection = http.client.HTTPConnection(HOST, port, timeout=2)
    try:
        connection.request("GET", probe.path, headers={"Accept": "application/json",
                                                       "Connection": "close"})
        reply = connection.getresponse()
        if reply.status != 200:
            return False, f"HTTP {reply.status}，预期为 200。"
        if probe.instance_header and (not instance or reply.getheader("X-TraceLoop-Instance") != instance):
            return False, "响应的实例标识与本次启动不符。"
        media = reply.headers.get_content_type()
        if media != "application/json" and not media.endswith("+json"):
            return False, "接口未返回约定的 JSON 类型。"
        raw = reply.read(_MAX_RESPONSE + 1)
        if len(raw) > _MAX_RESPONSE:
            return False, "接口响应超过 64 KiB。"
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
        if not isinstance(body, dict) or body.get(probe.field) != probe.expected:
            return False, "HTTP 200，响应字段与项目声明不符。"
        return True, f"GET {probe.path} 返回 200，{probe.field} 与预期一致。"
    except (OSError, http.client.HTTPException):
        return False, "本机接口暂未响应或连接中断。"
    except (ValueError, RecursionError):
        return False, "响应不是可验证的 JSON。"
    finally:
        connection.close()
