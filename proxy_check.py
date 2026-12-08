"""One-shot SOCKS5 UDP diagnostic; local fixture never exposes a public relay."""
import secrets
import socket
import struct
import threading
import time
from urllib.parse import unquote, urlsplit

TIMEOUT = 4


def read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            raise ConnectionError("closed")
        data.extend(part)
    return bytes(data)


def ipv4_header(address):
    return b"\x00\x00\x00\x01" + socket.inet_aton(address[0]) + struct.pack("!H", address[1])


def check_proxy(url, target, payload, validate):
    lines = []
    stage = "Конфигурация"
    try:
        parsed = urlsplit(url)
        if parsed.scheme.lower() != "socks5" or not parsed.hostname or not parsed.port:
            raise ValueError()
        user = unquote(parsed.username or "").encode("utf-8")
        password = unquote(parsed.password or "").encode("utf-8")
        if len(user) > 255 or len(password) > 255:
            raise ValueError()
        stage = "TCP-соединение"
        with socket.create_connection((parsed.hostname, parsed.port), timeout=TIMEOUT) as tcp:
            tcp.settimeout(TIMEOUT)
            lines.append("✅ TCP-соединение")
            stage = "SOCKS5 / авторизация"
            methods = b"\x00\x02" if user or password else b"\x00"
            tcp.sendall(b"\x05" + bytes([len(methods)]) + methods)
            version, method = read_exact(tcp, 2)
            if version != 5 or method not in methods:
                raise ValueError()
            if method == 2:
                tcp.sendall(b"\x01" + bytes([len(user)]) + user + bytes([len(password)]) + password)
                if read_exact(tcp, 2) != b"\x01\x00":
                    raise ValueError()
            lines.append("✅ SOCKS5 / согласование авторизации")
            stage = "UDP ASSOCIATE"
            tcp.sendall(b"\x05\x03\x00\x01" + b"\x00" * 6)
            version, reply, reserved, atyp = read_exact(tcp, 4)
            if version != 5 or reply != 0 or reserved != 0:
                return lines + [f"❌ UDP ASSOCIATE: код ответа {reply}"]
            if atyp == 1:
                host = socket.inet_ntoa(read_exact(tcp, 4))
            elif atyp == 3:
                host = read_exact(tcp, read_exact(tcp, 1)[0]).decode("ascii")
            else:
                raise ValueError()
            port = struct.unpack("!H", read_exact(tcp, 2))[0]
            if not port:
                raise ValueError()
            if host == "0.0.0.0":
                host = parsed.hostname
            lines.append("✅ UDP ASSOCIATE")
            stage = "UDP-запрос и ответ"
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                udp.settimeout(TIMEOUT)
                udp.connect((host, port))
                start = time.monotonic()
                udp.send(ipv4_header(target) + payload)
                data = udp.recv(4096)
                if len(data) < 10 or data[:10] != ipv4_header(target) or not validate(data[10:]):
                    raise ValueError()
                elapsed = (time.monotonic() - start) * 1000
            lines.append(f"✅ UDP-запрос и ответ: {elapsed:.0f} мс")
    except (OSError, ValueError, UnicodeError) as exc:
        lines.append(f"❌ {stage}: {type(exc).__name__}")
    return lines


def local_test():
    """One client, one UDP destination, loopback only, sockets close after test."""
    with socket.socket() as listener, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as relay, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as echo:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        relay.bind(("127.0.0.1", 0))
        echo.bind(("127.0.0.1", 0))
        for sock in (listener, relay, echo):
            sock.settimeout(TIMEOUT)
        target = echo.getsockname()
        payload = secrets.token_bytes(16)

        def fixture():
            try:
                tcp, _ = listener.accept()
                with tcp:
                    tcp.settimeout(TIMEOUT)
                    if read_exact(tcp, 3) != b"\x05\x01\x00":
                        return
                    tcp.sendall(b"\x05\x00")
                    if read_exact(tcp, 10) != b"\x05\x03\x00\x01" + b"\x00" * 6:
                        return
                    tcp.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", relay.getsockname()[1]))
                    packet, client = relay.recvfrom(1024)
                    if packet != ipv4_header(target) + payload:
                        return
                    relay.sendto(packet[10:], target)
                    request, sender = echo.recvfrom(1024)
                    echo.sendto(request, sender)
                    reply, sender = relay.recvfrom(1024)
                    if sender == target:
                        relay.sendto(ipv4_header(target) + reply, client)
            except OSError:
                pass

        thread = threading.Thread(target=fixture, daemon=True)
        thread.start()
        try:
            return check_proxy(f"socks5://127.0.0.1:{listener.getsockname()[1]}", target, payload, lambda data: data == payload)
        finally:
            thread.join(timeout=TIMEOUT + 1)


def configured_test(url):
    # Single ordinary DNS query to a public recursive resolver, no game traffic.
    transaction = secrets.token_bytes(2)
    query = transaction + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x07example\x03com\x00\x00\x01\x00\x01"
    return check_proxy(url, ("1.1.1.1", 53), query, lambda data: len(data) >= 12 and data[:2] == transaction and bool(data[2] & 0x80))


if __name__ == "__main__":
    print("\n".join(local_test()))
