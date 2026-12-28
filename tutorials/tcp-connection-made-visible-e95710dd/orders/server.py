#!/usr/bin/env python3
# orders: a small HTTP service that answers every request with the number of open orders.
# One thread per connection.

import socket
import threading
import time

# Every connection the service is working on, so a shutdown could wait for them.
open_conns = {}


def handle(conn, addr):
    open_conns[addr] = conn
    request = conn.recv(4096)
    if not request:
        # The client hung up without asking for anything. Nothing to answer.
        return

    body = b'{"open_orders": 42}\n'
    conn.sendall(
        b"HTTP/1.0 200 OK\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: %d\r\n\r\n" % len(body) + body
    )
    print(f"200 GET / from {addr[0]}:{addr[1]}", flush=True)
    conn.close()
    del open_conns[addr]


def main():
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", 8000))
    server.listen(16)
    print("orders: listening on :8000", flush=True)

    while True:
        try:
            conn, addr = server.accept()
        except OSError:
            time.sleep(0.1)
            continue
        threading.Thread(target=handle, args=(conn, addr), daemon=True).start()


if __name__ == "__main__":
    main()
