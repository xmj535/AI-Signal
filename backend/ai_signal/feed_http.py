"""RSS requests pin each direct connection to a validated public destination."""
import http.client
import ipaddress
import socket
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread, Timer
from urllib.parse import urljoin, urlsplit

from .collection_http import CollectionError


_DNS_SLOTS = BoundedSemaphore(4)
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_TRANSLATION = ipaddress.ip_network("64:ff9b::/96")
_LOCAL_TRANSLATION = ipaddress.ip_network("64:ff9b:1::/48")


def public_address(value):
    if "%" in value:
        return False
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if address.version == 6:
        if address.ipv4_mapped is not None:
            return public_address(str(address.ipv4_mapped))
        if address.sixtofour or address.teredo or address in _TRANSLATION or address in _LOCAL_TRANSLATION:
            return False
    return address.is_global and not address.is_multicast and not address.is_reserved and address not in _CGNAT


def _lookup(host, port, timeout):
    if not _DNS_SLOTS.acquire(timeout=timeout):
        raise CollectionError("订阅地址解析超时")
    result = Queue(maxsize=1)

    def resolve():
        try:
            result.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except OSError:
            result.put([])
        finally:
            _DNS_SLOTS.release()

    Thread(target=resolve, daemon=True).start()
    try:
        addresses = result.get(timeout=timeout)
    except Empty:
        raise CollectionError("订阅地址解析超时") from None
    if not addresses or any(not public_address(record[4][0]) for record in addresses):
        raise CollectionError("订阅地址必须指向公开网络")
    return addresses


def _connect(addresses, budget):
    for family, kind, protocol, _, target in addresses:
        stream = socket.socket(family, kind, protocol)
        try:
            stream.settimeout(budget.timeout(8))
            stream.connect(target)
            if stream.getpeername()[0] != target[0] or not public_address(stream.getpeername()[0]):
                raise CollectionError("订阅连接地址不符合公开网络要求")
            return stream
        except OSError:
            stream.close()
        except BaseException:
            stream.close()
            raise
    raise CollectionError("无法连接订阅服务器")


def _hop(url, budget, max_bytes):
    url_parts = urlsplit(url)
    port = url_parts.port or (443 if url_parts.scheme == "https" else 80)
    host = url_parts.hostname
    addresses = _lookup(host, port, budget.timeout(5))
    factory = http.client.HTTPSConnection if url_parts.scheme == "https" else http.client.HTTPConnection
    connection = factory(host, port, timeout=budget.timeout(8))
    # HTTPConnection retains the original Host and HTTPSConnection verifies TLS against it.
    connection._create_connection = lambda *_args, **_kwargs: _connect(addresses, budget)
    path = url_parts.path or "/"
    if url_parts.query or url.endswith("?"):
        path += "?" + url_parts.query
    try:
        connection.connect()
        stream = connection.sock

        def interrupt():
            try:
                stream.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = Timer(budget.timeout(15), interrupt)
        timer.daemon = True
        timer.start()
        try:
            connection.request("GET", path, headers={
                "User-Agent": "AI-Signal/0.1 collection", "Accept-Encoding": "identity",
            })
            with connection.getresponse() as response:
                if response.status != 200:
                    return response.status, response.getheader("Location"), b""
                if response.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise CollectionError("订阅响应使用不支持的编码")
                body = bytearray()
                while chunk := response.read1(65536):
                    budget.timeout(8)
                    if len(body) + len(chunk) > max_bytes:
                        raise CollectionError("订阅响应超过大小上限")
                    body.extend(chunk)
                if response.length not in (None, 0):
                    raise CollectionError("订阅响应不完整")
                budget.timeout(8)
                return response.status, None, bytes(body)
        finally:
            timer.cancel()
    except (OSError, http.client.HTTPException, UnicodeError, ValueError) as error:
        if isinstance(error, CollectionError):
            raise
        raise CollectionError("无法读取订阅响应") from None
    finally:
        connection.close()


def fetch_feed(url, budget, *, max_bytes):
    from .collection_settings import SettingsError, normalize_url
    from urllib.parse import quote

    for index in range(5):
        try:
            url = normalize_url(url)
        except SettingsError:
            raise CollectionError("订阅地址格式无效", code="feed_format") from None
        status, location, body = _hop(quote(url, safe=":/?&=[]!$'()*+,;%@-._~"), budget, max_bytes)
        if status not in (301, 302, 303, 307, 308):
            return status, {}, body
        if not location or index == 4:
            break
        try:
            url = urljoin(url, location)
        except ValueError:
            raise CollectionError("订阅重定向地址无效") from None
    raise CollectionError("订阅重定向无效或超过次数限制")
