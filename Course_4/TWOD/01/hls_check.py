"""Проверка доступности HLS без запроса сегментов и дочерних плейлистов."""

import re
import socket
import ssl
from functools import lru_cache
from http.client import HTTPConnection, HTTPException, HTTPSConnection, InvalidURL
from ipaddress import ip_address
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPHandler, Request


class HlsTemporaryError(Exception):
    """Источник не удалось проверить из-за временной ошибки связи или сервера."""


@lru_cache(maxsize=1)
def _tls_context():
    return ssl.create_default_context()


def _public_connection(address, timeout, source_address):
    host, port = address
    records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not records:
        raise HlsTemporaryError("Нет адреса сервера HLS")
    ips = [ip_address(record[4][0]) for record in records]
    if any(not ip.is_global or ip.is_multicast for ip in ips):
        raise ValueError("Непубличный адрес HLS")
    # Подключаемся к проверенному адресу, оставляя исходное имя для Host и TLS.
    return socket.create_connection((str(ips[0]), port), timeout, source_address)


def _open(url):
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
        raise ValueError("Некорректный адрес HLS")

    def connection(host, timeout):
        if parts.scheme == "https":
            client = HTTPSConnection(host, timeout=timeout, context=_tls_context())
        else:
            client = HTTPConnection(host, timeout=timeout)
        client._create_connection = _public_connection
        return client

    request = Request(url)
    request.timeout = 6
    # Один запрос без автоматического перехода по Location.
    return HTTPHandler().do_open(connection, request)


def _is_manifest(body):
    lines = body.decode("utf-8-sig").splitlines()
    if not lines or lines[0].strip() != "#EXTM3U":
        return False
    media = any(re.fullmatch(r"#EXT-X-TARGETDURATION:[1-9]\d*", line) for line in lines)
    expect_uri = False
    for line in lines[1:]:
        line = line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            expect_uri = bool(re.search(r"[:,]\s*BANDWIDTH=[1-9]\d*(?:,|$)", line))
        elif line.startswith("#EXTINF:"):
            expect_uri = media and bool(re.match(r"#EXTINF:\d+(?:\.\d+)?,", line))
        elif line and not line.startswith("#"):
            return expect_uri and not re.search(r'[\s<>"]', line) and urlsplit(line).scheme in {"", "http", "https"}
    return False


def check_hls(url: str) -> bool:
    """Проверить структуру манифеста. Временный сбой вызывает HlsTemporaryError."""
    try:
        for _ in range(4):  # Первый запрос и не более трёх перенаправлений.
            with _open(url) as response:
                status = response.status
                if status in {301, 302, 303, 307, 308} and response.headers.get("Location"):
                    url = urljoin(url, response.headers["Location"])
                    continue
                if status in {408, 429} or status >= 500:
                    raise HlsTemporaryError(f"HLS недоступен (HTTP {status})")
                return status == 200 and _is_manifest(response.read(128 * 1024))
    except (ValueError, InvalidURL):
        return False
    except (OSError, HTTPException):
        raise HlsTemporaryError("Не удалось подключиться к серверу HLS") from None
    return False
