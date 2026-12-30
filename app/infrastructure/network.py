import logging
import socket
import struct
import threading

import urllib3
import yaml
from flask import current_app

from app.infrastructure.config import (
    CONFIG_FILENAME,
    _read_config,
    normalize_network_config,
)

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback.
    fcntl = None


SIOCGIFADDR = 0x8915


def register_network_refresh(app):
    """Web worker 按配置文件版本同步出站策略，任务进程沿用启动快照。"""
    config_path = app.config["ROOT_DIR"] / CONFIG_FILENAME
    last_version = None
    lock = threading.Lock()

    def signature():
        stat = config_path.stat()
        return stat.st_mtime_ns, stat.st_size, stat.st_ino

    def refresh_network():
        nonlocal last_version
        try:
            if signature() == last_version:
                return
            with lock:
                version = signature()
                if version != last_version:
                    config = _read_config(config_path)
                    network = normalize_network_config(config.get("network"))
                    app.config["NETWORK"] = network
                    suppress_insecure_request_warning(network["ssl_verify"])
                    last_version = version
        except (OSError, ValueError, yaml.YAMLError):
            logging.getLogger(__name__).warning("读取网络配置失败，继续使用当前配置。")

    app.extensions["refresh_network"] = refresh_network
    app.before_request(refresh_network)


def outbound_network_config() -> dict:
    return normalize_network_config(current_app.config.get("NETWORK", {}))


def suppress_insecure_request_warning(ssl_verify: bool) -> None:
    """外呼证书校验由配置关闭时，关闭 urllib3 的未校验请求告警。"""
    if not ssl_verify:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def access_urls(host: str, port: int) -> list[str]:
    return [
        f"http://[{address}]:{port}"
        if ":" in address and not address.startswith("[")
        else f"http://{address}:{port}"
        for address in access_addresses(host)
    ]


def access_addresses(host: str) -> list[str]:
    host = str(host or "").strip() or "127.0.0.1"
    if host == "::":
        return ["::1"]
    if host != "0.0.0.0":
        return [host]
    return _unique_addresses(
        [
            "127.0.0.1",
            *_interface_ipv4_addresses(),
            *_hostname_ipv4_addresses(),
        ]
    )


def _interface_ipv4_addresses() -> list[str]:
    if fcntl is None:
        return []

    addresses = []
    try:
        interfaces = socket.if_nameindex()
    except OSError:
        return addresses

    for _, name in interfaces:
        try:
            request = struct.pack("256s", name.encode("utf-8")[:15])
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                data = fcntl.ioctl(sock.fileno(), SIOCGIFADDR, request)
            addresses.append(socket.inet_ntoa(data[20:24]))
        except OSError:
            continue
    return addresses


def _hostname_ipv4_addresses() -> list[str]:
    addresses = []
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return addresses
    for info in infos:
        addresses.append(info[4][0])
    return addresses


def _unique_addresses(addresses: list[str]) -> list[str]:
    result = []
    seen = set()
    for address in addresses:
        if not address or address == "0.0.0.0" or address in seen:
            continue
        seen.add(address)
        result.append(address)
    return result
