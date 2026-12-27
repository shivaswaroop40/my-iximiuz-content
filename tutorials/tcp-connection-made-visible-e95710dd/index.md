---
kind: tutorial

title: "The TCP Connection, Made Visible: The SYN Queue, Teardown, and What Kubernetes Hides"

description: |
  Behind every Pod, Service, and ingress hop is a plain TCP connection with a state you can watch.
  Drop to a VM and observe the half-open SYN-RECV request socket, the teardown states that page you
  in production (CLOSE-WAIT, TIME-WAIT), and the same state machine across a Kubernetes NAT hop,
  all with ss, nstat, and conntrack.

categories:
  - networking
  - linux

tagz:
  - tcp
  - sockets
  - troubleshooting
  - ss

createdAt: 2026-12-27
updatedAt: 2026-12-27

cover: __static__/two-queues.png

playground:
  name: ubuntu-24-04

tasks:
  verify_syn_recv:
    run: |
      set -euo pipefail
      if [ -z "$(ss -Htan state syn-recv 'sport = :8080')" ]; then
        echo "No socket is sitting in SYN-RECV on port 8080 yet."
        exit 1
      fi
    hintcheck: |
      if ss -Htln 'sport = :8080' | grep -q .; then
        if [ "$(sysctl -n net.ipv4.tcp_synack_retries)" -lt 10 ]; then
          echo "The listener is up. Raise the SYN-ACK retries first (sudo sysctl -w net.ipv4.tcp_synack_retries=10), or the kernel drops the half-open connection after about a minute."
        else
          echo "The listener is up. Add the nft rule that drops the client's ACK, connect once, and re-run the ss command. If it has been more than ten minutes, the kernel gave up: connect again."
        fi
      else
        echo "Start the listener first: nc -l 127.0.0.1 8080 &"
      fi
      exit 0

  verify_close_wait:
    run: |
      set -euo pipefail
      if [ -z "$(ss -Htan state close-wait 'sport = :9090')" ]; then
        echo "No socket is in CLOSE-WAIT on port 9090 yet."
        exit 1
      fi
    hintcheck: |
      echo "Start the server that accepts but never closes, then run the client that half-closes with shutdown(SHUT_WR). The server side lands in CLOSE-WAIT."
      exit 0
---

A service in your cluster starts timing out. Not all the time, and not for everyone. The dashboards are
green: CPU is low, memory is fine, the pods are `Running`, and the readiness probes pass. The logs show
requests that never arrive. You restart the deployment and it helps for an hour, then the timeouts
come back.

Kubernetes has a lot of layers between a client and a process. A Service, a `kube-proxy` rule, an ingress
controller, a sidecar. Each one is useful, and each one is one more place you can't see into. But
underneath all of them, every request still rides a plain TCP connection, and that connection is in a
state the kernel will tell you about if you ask. Most of us never ask. We stay at `kubectl logs` and the
Grafana board, and when those look fine we are out of ideas.

This tutorial is about asking. We will not write a server or memorize the RFCs. We will take one
connection, watch it move through the states the kernel keeps for it, and learn to read those states with
`ss`, `nstat`, and `conntrack`. The two failures we reproduce, a stuck handshake and a connection nobody
closed, are the ones that produce exactly the symptom above.

The plan:

1. See the two queues the kernel keeps behind a single listening socket.
2. Freeze a connection half-open and read the request socket the kernel holds for it.
3. Watch a connection move through the states it dies in, and find the ones that pile up in production.
4. Follow the same state machine across a Kubernetes NAT hop, where `ss` on each end disagrees.

::remark-box
💡 This tutorial is a companion to [How Servers Work: A Hands-On Introduction to TCP Sockets](/tutorials/how-servers-work-tcp-sockets). That one builds a server and shows the accept queue filling up. This one picks up where the handshake begins and follows the connection to its grave.
::


## Two queues behind one socket

When a program calls `listen()`, it is easy to picture one queue of waiting connections. There are two.

::image-box
---
:src: __static__/two-queues.png
:alt: 'The SYN queue and the accept queue behind a listening socket.'
:max-width: 700px
---

_A connection is born in the SYN queue and grows up into the accept queue._
::

The **SYN queue** holds half-open connections. A client's `SYN` has arrived, the kernel has replied with a
`SYN-ACK`, and it is now waiting for the client's final `ACK`. Each entry here is not a full socket. It is
a lightweight **request socket**, a small kernel object that holds just enough to finish the handshake: the
sequence numbers, the peer's address, and the IP options for the connection. Its state is `SYN-RECV`.

The **accept queue** holds connections whose handshake is done. These are full sockets in the
`ESTABLISHED` state, waiting for the program to call `accept()` and start using them.

One connection moves through both:

1. The client's `SYN` arrives. The kernel builds a request socket, puts it in the SYN queue, sends the
   `SYN-ACK`, and the connection is `SYN-RECV`.
2. The client's `ACK` arrives. The kernel promotes the request socket to a full socket, moves it from the
   SYN queue to the accept queue, and the connection is `ESTABLISHED`.
3. The program calls `accept()` and takes the connection off the queue.

The companion tutorial shows what happens when the accept queue fills up. Here we are going to stop the
connection one step earlier, in the SYN queue, and look at the request socket while it waits.

::details-box
---
:summary: Counting accept-queue overflows with nstat
---

When the accept queue is full, the kernel drops the handshake and bumps a counter. `nstat` shows it. Reset
its history, start a listener with a backlog of 1 that never calls `accept()`, and connect five clients:

```bash
nstat -n
python3 -c 'import socket, time
s = socket.socket(); s.bind(("127.0.0.1", 7070)); s.listen(1); time.sleep(600)' &
for i in 1 2 3 4 5; do python3 -c 'import socket, time
s = socket.socket(); s.settimeout(30); s.connect(("127.0.0.1", 7070)); time.sleep(600)' & done
```

A few seconds later:

```bash
ss -tan '( sport = :7070 )'
nstat TcpExtListenOverflows TcpExtListenDrops
```

```text
State  Recv-Q Send-Q Local Address:Port Peer Address:Port Process
LISTEN 2      1          127.0.0.1:7070      0.0.0.0:*
ESTAB  0      0          127.0.0.1:7070    127.0.0.1:34890
ESTAB  0      0          127.0.0.1:7070    127.0.0.1:34878

#kernel
TcpExtListenOverflows           9                  0.0
TcpExtListenDrops               9                  0.0
```

On a `LISTEN` line, `Recv-Q` is how many connections wait in the accept queue and `Send-Q` is the backlog.
Two connections made it in. The other three clients keep resending their `SYN`, and every one the kernel
drops counts as an overflow. On a production host, a `ListenOverflows` number that keeps growing means the
application isn't calling `accept()` fast enough.
::


## Catch a connection half-open

A real handshake finishes in microseconds, so you cannot run `ss` fast enough to catch a connection in
`SYN-RECV`. We have to hold it there. The way to do that is to let the client's final `ACK` leave and make
sure the server never sees it. Then the server stays in `SYN-RECV`, resending its `SYN-ACK`, while the
client already believes the connection is up.

Add a firewall rule that drops the pure `ACK` going to port 8080:

```bash
sudo nft add table inet synlab
sudo nft add chain inet synlab out '{ type filter hook output priority 0; policy accept; }'
sudo nft add rule inet synlab out 'tcp dport 8080 tcp flags & (fin|syn|rst|ack) == ack drop'
```

The rule matches a segment whose only flag is `ACK`, so the opening `SYN` passes and the handshake begins,
but the final `ACK` that would complete it is dropped on the way out.

The server won't wait forever for that `ACK`. It resends its `SYN-ACK` with a doubling timeout (1s, 2s,
4s, ...), and after `net.ipv4.tcp_synack_retries` resends it drops the request socket. The default is 5,
which on this VM means the half-open connection is gone about a minute after you connect. Give yourself
more time:

```bash
sudo sysctl -w net.ipv4.tcp_synack_retries=10
```

With 10 retries the connection stays half-open for about ten minutes.

Now start a listener and connect to it once. The client sends its `SYN`, gets the `SYN-ACK`, and sends the
`ACK` that goes nowhere:

```bash
nc -l 127.0.0.1 8080 &
python3 -c 'import socket, time
s = socket.socket(); s.connect(("127.0.0.1", 8080)); print("client: connected"); time.sleep(600)' &
```

Look at the two ends of this connection:

```bash
ss -tano '( sport = :8080 or dport = :8080 )'
```

```text
State    Recv-Q Send-Q Local Address:Port  Peer Address:Port Process
LISTEN   0      1          127.0.0.1:8080       0.0.0.0:*
ESTAB    0      0          127.0.0.1:33314    127.0.0.1:8080
SYN-RECV 0      0          127.0.0.1:8080     127.0.0.1:33314 timer:(on,31sec,5)
```

Read the two lines that matter. The server side is `SYN-RECV`: the request socket, still in the SYN queue.
Its timer says the kernel has resent the `SYN-ACK` five times and will try again in 31 seconds. I took this
about half a minute after connecting. Run `ss` again and watch the count go up. The client side is
`ESTAB`: it sent its `ACK`, so as far as it knows the connection is open.

Both ends are telling the truth. They disagree because the final `ACK` never crossed between them, and
each end only knows what reached it. That's how a "connection timeout" can look like nothing on one side
and a live connection on the other.

::image-box
---
:src: __static__/handshake-split-brain.png
:alt: 'The final ACK is dropped: the client is ESTABLISHED while the server is still SYN-RECV.'
:max-width: 600px
---

_The client counts the handshake as done. The server never saw the last packet._
::

::simple-task
---
:tasks: tasks
:name: verify_syn_recv
---
#active
Waiting for a connection to sit in `SYN-RECV` on port 8080…

#completed
A connection is frozen half-open in the SYN queue.
::

::details-box
---
:summary: The request socket is where a real kernel bug once lived
---

The request socket you froze is a real kernel object. It carries the IP options
for the pending connection, and the kernel has to decide which child socket owns that memory when the
handshake completes.

In December 2026, Hyunwoo Kim wrote up a bug that lived in exactly this phase. When the final `ACK`
arrives, the kernel moves the request socket's IPv4 options (here, a Record Route option) to the new child
socket and clears the request's pointer. If two CPUs process the same request at once, both can read the
pointer before it is cleared, and two child sockets end up sharing one options object. When one child frees
it, the other still points at freed memory: a use-after-free. Kim chains it with other bugs into
pre-authentication remote code execution against a plain TCP listener. The write-up is
[THE TCP RCE](https://v4bel.github.io/linux/2026/12/24/the-tcp-rce.html).

You don't need any of that to read TCP state. I mention it because the `SYN-RECV` line on your screen is a
real structure with real ownership rules. The place you go to debug a timeout is also where kernel
correctness and security live.
::

When you are done, remove the rule and put the retry count back to its default:

```bash
sudo nft delete table inet synlab
sudo sysctl -w net.ipv4.tcp_synack_retries=5
```


## The states a connection dies in

Opening a connection is three packets. Closing one is four, and each side passes through its own states on
the way down. The states a connection gets stuck in are the ones that fill a production host.

::image-box
---
:src: __static__/teardown-states.png
:alt: 'TCP teardown: who ends up in CLOSE-WAIT and who ends up in TIME-WAIT.'
:max-width: 700px
---

_The side that closes first ends in TIME-WAIT. The side that is slow to close sits in CLOSE-WAIT._
::

Two of these states are the ones that page you:

- **CLOSE-WAIT** is the peer's state after it received a `FIN` but its application has not called `close()`
  yet. The kernel cannot finish the teardown on its own. A pile of `CLOSE-WAIT` sockets is almost always an
  application that leaks connections: it stopped reading, but it never closed.
- **TIME-WAIT** is where the active closer ends up once the exchange is done. Linux holds it for 60
  seconds so that late packets from the old connection can't be mistaken for a new one. Harmless for one
  connection. At high connection churn, thousands of them stack up and exhaust local ports.

Let's make a `CLOSE-WAIT` on purpose. Start a server that accepts one connection and then does nothing
with it, never reading and never closing:

```bash
python3 -c 'import socket, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", 9090)); s.listen(1)
conn, _ = s.accept(); time.sleep(600)' &
```

Then connect, send a little data, and half-close the sending side. A half-close sends a `FIN` without
tearing the whole socket down:

```bash
python3 -c 'import socket, time
s = socket.socket(); s.connect(("127.0.0.1", 9090))
s.sendall(b"hi"); s.shutdown(socket.SHUT_WR); time.sleep(600)' &
```

Look at both ends:

```bash
ss -tan '( sport = :9090 or dport = :9090 )'
```

```text
State      Recv-Q Send-Q Local Address:Port  Peer Address:Port Process
LISTEN     0      1          127.0.0.1:9090       0.0.0.0:*
FIN-WAIT-2 0      0          127.0.0.1:34536    127.0.0.1:9090
CLOSE-WAIT 3      0          127.0.0.1:9090     127.0.0.1:34536
```

The client is in `FIN-WAIT-2`: it sent its `FIN` and the server acknowledged it, so the client is waiting
for the server's `FIN` that will never come. The server is in `CLOSE-WAIT`, and its `Recv-Q` holds three
bytes: the two bytes of `hi` plus one for the `FIN`. The kernel received all of it. The application did
call `accept()`, but it never read from the connection and never called `close()` on it, so the connection
is stuck, and it will stay stuck for as long as that process runs.

A connection leak looks exactly like this. On a real host you would see not one `CLOSE-WAIT` but thousands,
all against the same service, and the fix is never in the kernel. Somewhere in the application, a
`close()` is missing.

::simple-task
---
:tasks: tasks
:name: verify_close_wait
---
#active
Waiting for a socket to sit in `CLOSE-WAIT` on port 9090…

#completed
A connection is stuck in CLOSE-WAIT, waiting for a `close()` that never comes.
::

::hint-box
---
:summary: Counting states on a busy host
---
To see how a real host looks, summarize every connection by state at once:

```bash
ss -tan | awk 'NR>1 {print $1}' | sort | uniq -c | sort -rn
```

A healthy host is mostly `ESTAB` with a handful of `TIME-WAIT`. A growing `CLOSE-WAIT` count points at an
application that leaks connections. A huge `TIME-WAIT` count points at very high connection churn, often a
client that opens a new connection per request instead of reusing one.
::


## The same machine, one NAT hop away

Everything so far happened on one host with loopback. In Kubernetes the two ends are usually on different
nodes, and there is a translation step in the middle. The state machine does not change. The addresses do.

::image-box
---
:src: __static__/k8s-hop.png
:alt: 'A client pod reaches a backend pod through a kube-proxy conntrack DNAT hop.'
:max-width: 720px
---

_The handshake is the same. kube-proxy and conntrack rewrite the addresses in the middle._
::

To see it, I ran an nginx pod behind a Service on a small cluster and opened one connection to the Service
from a client pod on another node. The Service's ClusterIP was `10.97.177.43:80`. No process listens on that
address anywhere. `kube-proxy` has programmed NAT rules on every node, so the first packet's destination is
rewritten to a real backend pod, here `10.244.2.3:80`, and the kernel's `conntrack` table remembers that
translation for every packet after it, replies included. The handshake and the states are the ones you
already know. Only the addresses get translated.

So `ss` on the two ends shows different peers for what is logically one connection. Inside the
client pod, the peer is the ClusterIP:

```text
State Recv-Q Send-Q Local Address:Port  Peer Address:Port Process
ESTAB 0      0         10.244.1.5:35573 10.97.177.43:80
```

Inside the backend pod, the peer is the client pod, and the ClusterIP appears nowhere, because by the time
the packet arrived its destination had already been rewritten:

```text
State Recv-Q Send-Q Local Address:Port Peer Address:Port Process
ESTAB 0      0         10.244.2.3:80     10.244.1.5:35573
```

The place that remembers the translation is `conntrack`, on the client's node (install it with
`sudo apt-get install conntrack` if the node doesn't have it):

```bash
sudo conntrack -L -p tcp -d 10.97.177.43 --dport 80 --state ESTABLISHED
```

```text
tcp      6 86383 ESTABLISHED src=10.244.1.5 dst=10.97.177.43 sport=35573 dport=80 src=10.244.2.3 dst=10.244.1.5 sport=80 dport=35573 [ASSURED] mark=0 use=1
conntrack v1.4.8 (conntrack-tools): 1 flow entries have been shown.
```

Read the two halves. The first is what the client sent: to `10.97.177.43:80`. The second is what the kernel
expects back after translation: from the backend pod on `10.244.2.3:80`. One connection, two views, joined by
a `conntrack` entry. When a Service connection behaves strangely, this table is where the truth is, and
`ESTABLISHED` here is the same `ESTABLISHED` you read with `ss`.

::remark-box
💡 The `conntrack` entry has its own idle timeout: the third column, `86383`, is the seconds it has left.
On this cluster `kube-proxy` set the timeout for established connections to 24 hours
(`net.netfilter.nf_conntrack_tcp_timeout_established = 86400`). A long-lived but silent connection, a
database pool that sits idle longer than that, can have its NAT entry expire out from under it, and then the
next packet is dropped.
That failure also shows up only at this layer, never in `kubectl logs`.
::


## Why read TCP state at all

The symptom we started with, an intermittent timeout with green dashboards, never shows a cause at the
layer most people look. The accept queue overflowed, or the app leaked `CLOSE-WAIT` sockets, or the
`conntrack` entry expired. All three are one `ss`, `nstat`, or `conntrack` command away, and none of them
appears in a log line.

Services and ingresses are worth having. But when one of them hides a failure instead of handling it, the
connection underneath still has a state, and you can read it.

Next time a connection "just times out", check those three places before you restart anything.


## Related on iximiuz Labs

- [How Servers Work: A Hands-On Introduction to TCP Sockets](/tutorials/how-servers-work-tcp-sockets). The companion to this tutorial. It builds a server and shows the accept queue overflowing, the step after the SYN queue we froze here.
- [Write a TCP Echo Server From Scratch](/challenges/write-tcp-echo-server). Put the socket workflow into your own hands.

## References

- [ss(8) manual page](https://man7.org/linux/man-pages/man8/ss.8.html)
- [TCP states and the connection lifecycle (RFC 9293)](https://www.rfc-editor.org/rfc/rfc9293)
- [conntrack-tools documentation](https://conntrack-tools.netfilter.org/)
- [THE TCP RCE, Hyunwoo Kim](https://v4bel.github.io/linux/2026/12/24/the-tcp-rce.html). The request-socket phase this tutorial observes, as the place a real kernel vulnerability lived.
