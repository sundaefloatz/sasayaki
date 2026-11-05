#!/usr/bin/env python3
r"""
lan_bridge.py -- expose the localhost-only Sasayaki dashboard on the LAN / Tailscale WITHOUT admin.

The dashboard's HttpListener can only bind http://localhost:8787/ unless it has a urlacl (admin), so
phones/other devices can't reach it. This is a tiny raw-socket reverse proxy (no urlacl needed, same
trick node-info-server uses): it listens on 0.0.0.0:<port>, rewrites the request's Host header to
localhost (so the dashboard accepts it) + forces Connection: close (one request per socket = simple,
correct framing for Range/media streaming), then byte-pipes both ways.

  python lan_bridge.py                 # 0.0.0.0:8788 -> 127.0.0.1:8787
  python lan_bridge.py --port 8788 --target-port 8787

Then on your phone (same Wi-Fi):  http://<this-pc-LAN-ip>:8788/library
Or point `tailscale serve` at :8788 for the ts.net URL.
"""
import socket, threading, argparse

TARGET = ("127.0.0.1", 8787)


def rewrite_headers(head: bytes, target_host: str) -> bytes:
    lines = head.split(b"\r\n")
    out, saw_conn = [], False
    for ln in lines:
        low = ln.lower()
        if low.startswith(b"host:"):
            out.append(f"Host: {target_host}".encode())
        elif low.startswith(b"connection:"):
            out.append(b"Connection: close"); saw_conn = True
        elif low.startswith(b"proxy-connection:"):
            continue
        else:
            out.append(ln)
    if not saw_conn:
        # insert before the trailing blank line(s)
        if out and out[-1] == b"":
            out.insert(len(out) - 1, b"Connection: close")
        else:
            out.append(b"Connection: close")
    return b"\r\n".join(out)


def pipe(src, dst):
    try:
        while True:
            b = src.recv(65536)
            if not b:
                break
            dst.sendall(b)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try: s.shutdown(socket.SHUT_RDWR)
            except OSError: pass


def handle(client, target, host_header):
    try:
        client.settimeout(30)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = client.recv(65536)
            if not chunk:
                client.close(); return
            buf += chunk
            if len(buf) > 1 << 20:
                break
        head, _, rest = buf.partition(b"\r\n\r\n")
        up = socket.create_connection(target, timeout=15)
        up.sendall(rewrite_headers(head, host_header) + b"\r\n\r\n" + rest)
        client.settimeout(None); up.settimeout(None)
        threading.Thread(target=pipe, args=(client, up), daemon=True).start()
        pipe(up, client)
    except OSError:
        try: client.close()
        except OSError: pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8788)
    ap.add_argument("--target-host", default=TARGET[0])
    ap.add_argument("--target-port", type=int, default=TARGET[1])
    ap.add_argument("--host-header", default="localhost:8787",
                    help="Host header sent upstream (dashboard binds 'localhost', so keep this)")
    a = ap.parse_args()
    target = (a.target_host, a.target_port)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((a.host, a.port)); srv.listen(128)
    print(f"[lan_bridge] {a.host}:{a.port} -> http://{target[0]}:{target[1]}  (Host rewritten, no admin)", flush=True)
    while True:
        try:
            c, _ = srv.accept()
            threading.Thread(target=handle, args=(c, target, a.host_header), daemon=True).start()
        except OSError:
            continue


if __name__ == "__main__":
    main()
