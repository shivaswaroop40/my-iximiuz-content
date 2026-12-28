---
kind: tutorial

title: "The TCP Connection, Made Visible: Debugging a Service That Stops Answering"

description: |
  A service times out. The process is up, the CPU is idle, and the log has no errors: the requests just
  stop. Follow the incident down to the TCP layer with ss and nstat, through a full accept queue,
  hundreds of CLOSE-WAIT sockets, and a file descriptor limit, to the one missing close() behind all of it.

categories:
  - networking
  - linux

tagz:
  - tcp
  - sockets
  - troubleshooting
  - ss

createdAt: 2026-12-27
updatedAt: 2026-12-28

cover: __static__/two-queues.png

playground:
  name: ubuntu-24-04
  startupFiles:
  - path: /home/laborant/orders
    source: __static__/orders.tar.gz
    extract: true
    owner: laborant
  - path: /etc/default/code-server
    content: |
      CODE_SERVER_PATH=/home/laborant/orders
    owner: root
    mode: "644"

tasks:
  init_orders:
    init: true
    user: root
    timeout_seconds: 120
    run: |
      set -euo pipefail
      install -d -m 755 /usr/local/lib/orders
      cat > /usr/local/lib/orders/clients.py <<'PY'
      #!/usr/bin/env python3
      # The traffic in front of orders: a load balancer's TCP health check, and users asking for /.
      import socket
      import threading
      import time


      def health_check():
          # Opens a connection and closes it again: "is anything listening?"
          while True:
              try:
                  s = socket.create_connection(("127.0.0.1", 8000), timeout=1)
                  s.close()
              except OSError:
                  pass
              time.sleep(0.25)


      def user():
          while True:
              try:
                  s = socket.create_connection(("127.0.0.1", 8000), timeout=3)
                  s.settimeout(3)
                  s.sendall(b"GET / HTTP/1.0\r\n\r\n")
                  if not s.recv(4096):
                      print("GET /: connection closed without a reply", flush=True)
                  s.close()
              except OSError as e:
                  print(f"GET /: {e}", flush=True)
              time.sleep(1)


      threading.Thread(target=health_check, daemon=True).start()
      user()
      PY
      chmod 644 /usr/local/lib/orders/clients.py
      cat > /etc/systemd/system/orders.service <<'UNIT'
      [Unit]
      Description=orders API
      After=network.target

      [Service]
      User=laborant
      WorkingDirectory=/home/laborant/orders
      ExecStart=/usr/bin/python3 -u /home/laborant/orders/server.py
      Restart=always
      LimitNOFILE=256

      [Install]
      WantedBy=multi-user.target
      UNIT
      cat > /etc/systemd/system/orders-clients.service <<'UNIT'
      [Unit]
      Description=Traffic in front of orders: health checks and users
      After=orders.service

      [Service]
      User=laborant
      ExecStart=/usr/bin/python3 -u /usr/local/lib/orders/clients.py
      Restart=always

      [Install]
      WantedBy=multi-user.target
      UNIT
      systemctl daemon-reload
      systemctl enable --now orders orders-clients

  verify_orders_fixed:
    user: laborant
    timeout_seconds: 30
    run: |
      set -euo pipefail
      pid=$(systemctl show -p MainPID --value orders)
      if [ "$pid" = 0 ] || ! systemctl is-active -q orders-clients; then
        echo "orders or orders-clients is not running."
        exit 1
      fi
      up=$(ps -o etimes= -p "$pid" | tr -d ' ')
      if [ "$up" -lt 30 ]; then
        echo "orders started ${up}s ago. It needs 30 seconds under traffic before this check means anything."
        exit 1
      fi
      leaked=$(ss -Htan state close-wait 'sport = :8000' | wc -l)
      if [ "$leaked" -gt 5 ]; then
        echo "$leaked connections to orders are sitting in CLOSE-WAIT."
        exit 1
      fi
      curl -fsS -m 3 localhost:8000/ >/dev/null
    hintcheck: |
      if ! systemctl is-active -q orders || ! systemctl is-active -q orders-clients; then
        echo "orders or its traffic isn't running. Start both: sudo systemctl start orders orders-clients"
      else
        leaked=$(ss -Htan state close-wait 'sport = :8000' | wc -l)
        if [ "$leaked" -gt 5 ]; then
          echo "$leaked connections to orders are in CLOSE-WAIT. A restart clears them for a minute, then they come back. Find the code path that skips close()."
        else
          echo "No leak right now. If you just restarted orders, wait 30 seconds and check again."
        fi
      fi
      exit 0
---

The `orders` service on this machine has stopped answering, and you're the one who got paged.

The odd part is how healthy it looks. The process is up. It's using no CPU. Its log has no errors in it:
the requests stop arriving. Restarting it fixes everything, for about a minute.

The usual tools run out of things to say in an incident like this. Underneath every HTTP
request there's a TCP connection, and the kernel keeps track of each one: what state it's in, how many
bytes are waiting in it, which process owns it. It shows you all of that if you ask. In this tutorial
we ask, with `ss` and `nstat`, and follow this one incident down to the line of code behind it.

::remark-box
💡 This tutorial is a companion to [How Servers Work: A Hands-On Introduction to TCP Sockets](/tutorials/how-servers-work-tcp-sockets). That one builds a server from the socket calls up. This one assumes you know roughly what `listen()` and `accept()` do and spends its time on what the kernel shows you when they go wrong.
::


## Something is wrong with orders

The playground started two services when it booted. `orders` is a small HTTP API on port 8000, and its
code is open in the IDE. `orders-clients` is the traffic in front of it: a user asking for `/` about once a
second, and a load balancer's TCP health check four times a second. Ask `orders` for something yourself:

```bash
curl -m 5 localhost:8000
```

```text
curl: (28) Connection timed out after 5002 milliseconds
```

If it answers, the playground started a moment ago. Give it a minute and try again.

Check the process first, the way you would on any host:

```bash
systemctl status orders --no-pager
```

```text
● orders.service - orders API
     Loaded: loaded (/etc/systemd/system/orders.service; enabled; preset: enabled)
     Active: active (running) since Mon 2026-12-28 09:34:59 UTC; 1min 47s ago
   Main PID: 1021 (python3)
      Tasks: 1 (limit: 12016)
     Memory: 10.7M (peak: 11.3M)
        CPU: 266ms
     CGroup: /system.slice/orders.service
             └─1021 /usr/bin/python3 -u /home/laborant/orders/server.py
```

It's running. It has used a quarter of a second of CPU in almost two minutes, and it has one thread, the
main one, so no request is stuck halfway through either. Now the logs, from both ends:

```bash
sudo journalctl -u orders -n 3 --no-pager
sudo journalctl -u orders-clients -n 3 --no-pager
```

```text
Dec 28 09:35:59 ubuntu-01 python3[1021]: 200 GET / from 127.0.0.1:54908
Dec 28 09:36:00 ubuntu-01 python3[1021]: 200 GET / from 127.0.0.1:54944
Dec 28 09:36:01 ubuntu-01 python3[1021]: 200 GET / from 127.0.0.1:54980
Dec 28 09:36:37 ubuntu-01 python3[1022]: GET /: timed out
Dec 28 09:36:41 ubuntu-01 python3[1022]: GET /: timed out
Dec 28 09:36:45 ubuntu-01 python3[1022]: GET /: timed out
```

The last request `orders` served was at 09:36:01. The user has been timing out ever since, and `orders`
hasn't logged a thing. As far as the application knows, nobody has asked it anything for 45 seconds.

So did the requests reach it at all?


## Where the requests went

When a program calls `listen()`, it's easy to picture one queue of waiting connections. There are two.

::image-box
---
:src: __static__/two-queues.png
:alt: 'The SYN queue and the accept queue behind a listening socket.'
:max-width: 700px
---

_A connection is born in the SYN queue and grows up into the accept queue._
::

The **SYN queue** holds half-open connections. A client's `SYN` has arrived, the kernel has replied with a
`SYN-ACK`, and it's waiting for the client's final `ACK`.

The **accept queue** holds connections whose handshake is done. These are full sockets in `ESTABLISHED`,
waiting for the program to call `accept()` and take them.

The kernel does the whole handshake on its own. The application isn't involved until it calls `accept()`.
`ss -tln` shows listening sockets, and on a listening socket the two queue columns mean something
different from usual:

```bash
ss -tln 'sport = :8000'
```

```text
State  Recv-Q Send-Q Local Address:Port Peer Address:PortProcess
LISTEN 17     16           0.0.0.0:8000      0.0.0.0:*
```

`Send-Q` is the backlog `orders` asked for with `listen(16)`. `Recv-Q` is how many finished connections are
waiting for `accept()`. Linux lets one more in than the backlog says, so 17 out of 16 means the queue is
full. Once it's full, the kernel drops every new `SYN`. The client never hears why. It resends the `SYN`,
waits longer each time, and eventually gives up, which is the `Connection timed out` you got from `curl`.

Every `SYN` dropped this way gets counted. Read the counter twice, five seconds apart:

```bash
nstat -az TcpExtListenOverflows; sleep 5; nstat -az TcpExtListenOverflows
```

```text
#kernel
TcpExtListenOverflows           58                 0.0
#kernel
TcpExtListenOverflows           65                 0.0
```

Seven more in five seconds. On a real host, this counter going up is the clearest sign that an
application isn't calling `accept()` fast enough.

The requests did arrive, then. The kernel took them as far as it could and is holding them for an
application that has stopped picking them up. The log is quiet because `orders` has never seen these
connections.


## Slow, or stuck?

The usual reason for a full accept queue is a server that can't keep up. That doesn't fit: `orders` is
idle. Something else is keeping it from calling `accept()`. Count every connection on port 8000 by state:

```bash
ss -tan '( sport = :8000 or dport = :8000 )' | awk 'NR>1 {print $1}' | sort | uniq -c | sort -rn
```

```text
    268 CLOSE-WAIT
     62 FIN-WAIT-2
     16 TIME-WAIT
      2 SYN-SENT
      2 ESTAB
      1 LISTEN
```

A service with nothing to do is holding 268 connections in `CLOSE-WAIT`. To see why that's bad, look at
how a connection closes. Opening one takes three packets. Closing one takes four, and each side passes
through its own states on the way down.

::image-box
---
:src: __static__/teardown-states.png
:alt: 'TCP teardown: who ends up in CLOSE-WAIT and who ends up in TIME-WAIT.'
:max-width: 700px
---

_The side that closes first ends in TIME-WAIT. The side that is slow to close sits in CLOSE-WAIT._
::

`CLOSE-WAIT` is where a socket waits after the other side has sent its `FIN`, until the application calls
`close()`. Without that call, the teardown can't finish. So 268 `CLOSE-WAIT` sockets mean 268 times a
client hung up and `orders` never closed its end. The `FIN-WAIT-2` sockets are the other half of the same
connections: the clients' ends, waiting for a `FIN` that isn't coming. The kernel gives up on those after
a minute, which is why there are fewer of them.

Add `-p` to see who owns the stuck ones:

```bash
ss -tanp state close-wait 'sport = :8000' | head -3
```

```text
Recv-Q Send-Q Local Address:Port Peer Address:Port Process
0      0          127.0.0.1:8000    127.0.0.1:46856 users:(("python3",pid=1021,fd=134))
0      0          127.0.0.1:8000    127.0.0.1:47070 users:(("python3",pid=1021,fd=151))
```

`orders` (pid 1021), through file descriptors 134 and 151.


## Out of descriptors

Every open socket costs its process a file descriptor, and a process can only have so many. Count the
ones `orders` has and look up its limit:

```bash
pid=$(systemctl show -p MainPID --value orders)
ls /proc/$pid/fd | wc -l
grep 'open files' /proc/$pid/limits
```

```text
256
Max open files            256                  256                  files
```

Put it together. To accept a connection, a process needs a new file descriptor to put it in.
`orders` has none left, so `accept()` fails. Its accept loop catches the error and tries again a moment
later, forever, without logging anything. The queue behind it fills, and the kernel drops new `SYN`s. The
timeouts, the quiet log and the idle process all come from one cause.

Now do what whoever got paged before you did, and restart it:

```bash
sudo systemctl restart orders
curl -m 5 localhost:8000
```

```text
{"open_orders": 42}
```

It answers. Watch the `CLOSE-WAIT` count for half a minute:

```bash
for i in 1 2 3 4 5 6; do
  sleep 5
  echo "$(date +%T)  $(ss -Htan state close-wait 'sport = :8000' | wc -l) in CLOSE-WAIT"
done
```

```text
09:37:09  17 in CLOSE-WAIT
09:37:14  37 in CLOSE-WAIT
09:37:19  57 in CLOSE-WAIT
09:37:24  77 in CLOSE-WAIT
09:37:29  97 in CLOSE-WAIT
09:37:34  117 in CLOSE-WAIT
```

Twenty every five seconds, four a second. At that rate 256 descriptors last about a minute, and then
you're back where you started. A restart closes every leaked socket at once, which is why it "fixes"
the incident and why the fix never lasts. In production, with a higher limit and a slower leak, that
minute turns into an hour or a day.


## Find the leak

Something connects four times a second and hangs up, and `orders` never closes its end. You've already
met the client that does that.

Your job: find the code path in `~/orders/server.py` that skips `close()`, and fix it so `orders` stays
fixed. A restart alone won't pass the check below. It waits until `orders` has run for 30 seconds under
traffic, and then counts `CLOSE-WAIT` sockets.

::hint-box
---
:summary: Hint 1: which client
---
The health check. It opens a connection and closes it straight away without sending anything: all it
wants to know is whether something is listening. On the server side, `recv()` on that connection returns
empty bytes, which is how a socket tells you the other side has hung up.
::

::hint-box
---
:summary: Hint 2: where the close() goes missing
---
In `handle()`, the `if not request:` branch returns early. It skips both `conn.close()` and
`del open_conns[addr]`, so the socket stays open and stays referenced. Put the cleanup where every path
runs it:

```python
def handle(conn, addr):
    open_conns[addr] = conn
    try:
        request = conn.recv(4096)
        if not request:
            # The client hung up without asking for anything. Nothing to answer.
            return
        # ... build and send the response as before ...
    finally:
        conn.close()
        del open_conns[addr]
```

Then `sudo systemctl restart orders`. Raising `LimitNOFILE` instead only buys time.
::

::simple-task
---
:tasks: tasks
:name: verify_orders_fixed
---
#active
Waiting for `orders` to run for 30 seconds under traffic without leaking connections…

#completed
`orders` stays up under traffic, and nothing piles up in CLOSE-WAIT.
::

Once it passes, run the state count from earlier again:

```bash
ss -tan '( sport = :8000 or dport = :8000 )' | awk 'NR>1 {print $1}' | sort | uniq -c | sort -rn
```

```text
    345 TIME-WAIT
      1 LISTEN
```

No `CLOSE-WAIT`, and `ls /proc/$pid/fd | wc -l` (with the new pid) drops to 4. The 345 `TIME-WAIT` sockets
are what healthy short connections leave behind. Now that `orders` closes its end, every teardown
finishes, and whichever side closed first waits 60 seconds in `TIME-WAIT` in case a late packet from the
old connection turns up. At five connections a second that's harmless. At thousands a second they use up local ports, and the fix there is a client that reuses its
connections.


## The other place a connection can break

Everything in this incident happened after the handshake. A handshake can also stall halfway: the
client's final `ACK` leaves but never reaches the server, lost to a congested link or a firewall rule that
only lets traffic through one way. Then the two ends disagree about whether a connection exists.

::image-box
---
:src: __static__/handshake-split-brain.png
:alt: 'The final ACK is dropped: the client is ESTABLISHED while the server is still SYN-RECV.'
:max-width: 600px
---

_The client counts the handshake as done. The server never saw the last packet._
::

The client is in `ESTABLISHED` and starts sending. The server is in `SYN-RECV`, still in the SYN queue,
resending its `SYN-ACK` with a doubling timeout. After `net.ipv4.tcp_synack_retries` tries (5 by
default, about a minute) it gives up. If `ss -tan state syn-recv` ever shows a pile of these, look at the
path between the two machines, not at the application.

One last thing for Kubernetes: every pod has its own network namespace, so `ss` on the node doesn't show a
pod's sockets. Run it inside the pod's namespace instead, for example with
`nsenter -t <container pid> -n ss -tan` on the node. Everything on this page reads the same there.


## Related on iximiuz Labs

- [How Servers Work: A Hands-On Introduction to TCP Sockets](/tutorials/how-servers-work-tcp-sockets). The companion to this tutorial. It builds a server from the socket calls up.
- [Write a TCP Echo Server From Scratch](/challenges/write-tcp-echo-server). Put the socket workflow into your own hands.

## References

- [ss(8) manual page](https://man7.org/linux/man-pages/man8/ss.8.html)
- [TCP states and the connection lifecycle (RFC 9293)](https://www.rfc-editor.org/rfc/rfc9293)
- [THE TCP RCE, Hyunwoo Kim](https://v4bel.github.io/linux/2026/12/24/the-tcp-rce.html). A 2026 kernel bug in the `SYN-RECV` request-socket phase.
