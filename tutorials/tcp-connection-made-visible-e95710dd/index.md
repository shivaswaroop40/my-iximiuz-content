---
kind: tutorial

title: "The TCP Connection, Made Visible: Debugging the Timeouts Your Dashboards Miss"

description: |
  A service times out, the dashboards are green, and the logs show requests that never arrive. Work the
  incident at the layer underneath: reproduce the three usual suspects (a full accept queue, a connection
  leak, and a NAT entry pointing at a pod that is gone), read each one with ss, nstat, and conntrack, then
  diagnose and fix a service you haven't seen before.

categories:
  - networking
  - linux
  - kubernetes

tagz:
  - tcp
  - sockets
  - troubleshooting
  - ss
  - conntrack

createdAt: 2026-12-27
updatedAt: 2026-12-28

cover: __static__/two-queues.png

playground:
  name: k8s-omni
  startupFiles:
  - path: /home/laborant/orders
    source: __static__/orders.tar.gz
    extract: true
    owner: laborant
    machines: [dev-machine]
  - path: /etc/default/code-server
    content: |
      CODE_SERVER_PATH=/home/laborant/orders
    owner: root
    mode: "644"
    machines: [dev-machine]

tasks:
  init_orders:
    init: true
    machine: dev-machine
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

  init_conntrack:
    init: true
    machine: node-01
    user: root
    timeout_seconds: 600
    run: |
      set -euo pipefail
      export DEBIAN_FRONTEND=noninteractive
      for i in 1 2 3 4 5; do
        apt-get update -qq && apt-get install -y -qq conntrack && break
        sleep 10
      done
      command -v conntrack

  init_cluster:
    init: true
    machine: dev-machine
    user: laborant
    timeout_seconds: 900
    run: |
      set -euo pipefail
      for i in $(seq 1 400); do
        kubectl get --raw /readyz >/dev/null 2>&1 && break
        sleep 2
      done
      kubectl get --raw /readyz >/dev/null
      for i in $(seq 1 120); do
        [ "$(kubectl get nodes --no-headers 2>/dev/null | grep -cw Ready || true)" -ge 3 ] && break
        sleep 5
      done
      # The page runs conntrack on node-01 over SSH: trust its host key up front.
      install -d -m 700 /home/laborant/.ssh
      ssh-keyscan -H node-01 >> /home/laborant/.ssh/known_hosts 2>/dev/null
      ssh -n -o BatchMode=yes node-01 true
      kubectl apply -f - <<'EOF'
      apiVersion: apps/v1
      kind: Deployment
      metadata:
        name: api
      spec:
        replicas: 3
        selector:
          matchLabels:
            app: api
        template:
          metadata:
            labels:
              app: api
          spec:
            containers:
            - name: echo
              image: ghcr.io/iximiuz/labs/busybox:latest
              command: ["sh", "-c", "nc -lk -p 8080 -e cat"]
              ports:
              - containerPort: 8080
      ---
      apiVersion: v1
      kind: Service
      metadata:
        name: api
      spec:
        selector:
          app: api
        ports:
        - port: 80
          targetPort: 8080
      ---
      apiVersion: v1
      kind: Pod
      metadata:
        name: client
      spec:
        nodeName: node-01
        containers:
        - name: client
          image: ghcr.io/iximiuz/labs/busybox:latest
          command: ["sleep", "infinity"]
      EOF
      kubectl rollout status deployment/api --timeout=300s
      kubectl wait pod/client --for=condition=Ready --timeout=300s

  verify_overflow:
    machine: dev-machine
    user: laborant
    run: |
      set -euo pipefail
      if [ -z "$(ss -Htan state syn-sent 'dport = :7070')" ]; then
        echo "No client is stuck in SYN-SENT on port 7070 yet."
        exit 1
      fi
    hintcheck: |
      if ss -Htln 'sport = :7070' | grep -q .; then
        echo "The listener is up. Start the four clients and run ss again: the last two should hang in SYN-SENT."
      else
        echo "Start the listener that never calls accept() first."
      fi
      exit 0

  verify_syn_recv:
    machine: dev-machine
    user: laborant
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
          echo "The listener is up. Add the nft rule that drops the client's ACK, connect once, and run the ss command again. If it has been more than ten minutes, the kernel gave up: connect again."
        fi
      else
        echo "Start the listener first: nc -l 127.0.0.1 8080 &"
      fi
      exit 0

  verify_close_wait:
    machine: dev-machine
    user: laborant
    run: |
      set -euo pipefail
      if [ -z "$(ss -Htan state close-wait 'sport = :9090')" ]; then
        echo "No socket is in CLOSE-WAIT on port 9090 yet."
        exit 1
      fi
    hintcheck: |
      echo "Start the server that accepts but never closes, then run the client that half-closes with shutdown(SHUT_WR). The server side lands in CLOSE-WAIT."
      exit 0

  verify_nat_hop:
    machine: dev-machine
    user: laborant
    run: |
      set -euo pipefail
      ip=$(kubectl get svc api -o jsonpath='{.spec.clusterIP}')
      if ! ssh -n -o BatchMode=yes -o StrictHostKeyChecking=accept-new node-01 sudo conntrack -L -p tcp -d "$ip" --dport 80 --state ESTABLISHED 2>/dev/null | grep -q ESTABLISHED; then
        echo "No ESTABLISHED connection to the api Service in the conntrack table on node-01 yet."
        exit 1
      fi
    hintcheck: |
      echo "Open a second terminal tab on dev-machine, run kubectl exec -it client -- nc api 80, and leave it open."
      exit 0

  verify_stale_backend:
    machine: dev-machine
    user: laborant
    run: |
      set -euo pipefail
      ip=$(kubectl get svc api -o jsonpath='{.spec.clusterIP}')
      if ! kubectl exec client -- netstat -tn 2>/dev/null | grep "$ip:80" | grep -q CLOSE_WAIT; then
        echo "The client pod has no connection to the api Service in CLOSE_WAIT yet."
        exit 1
      fi
      live=$(kubectl get endpointslices -l kubernetes.io/service-name=api -o jsonpath='{range .items[*].endpoints[*]}{.addresses[0]}{"\n"}{end}')
      stale=0
      for b in $(ssh -n -o BatchMode=yes -o StrictHostKeyChecking=accept-new node-01 sudo conntrack -L -p tcp -d "$ip" --dport 80 2>/dev/null | awk '{n=0; for (i=1; i<=NF; i++) if ($i ~ /^src=/ && ++n == 2) print substr($i, 5)}'); do
        grep -qx "$b" <<<"$live" || stale=1
      done
      if [ "$stale" -ne 1 ]; then
        echo "The conntrack table on node-01 has no entry pointing at a pod that is gone."
        exit 1
      fi
    hintcheck: |
      echo "Keep the nc session open in the other tab, delete the backend pod that conntrack names, and check the client with netstat again."
      exit 0

  verify_orders_fixed:
    machine: dev-machine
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
      if ! systemctl is-active -q orders; then
        echo "Start the service and its traffic first: sudo systemctl start orders orders-clients"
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

A service in your cluster starts timing out. Not all the time, and not for everyone. The dashboards are
green: CPU is low, memory is fine, the pods are `Running`, and the readiness probes pass. The logs show
requests that never arrive. You restart the deployment and it helps for an hour, then the timeouts
come back.

When everything you can see looks fine, the problem is usually in something you aren't looking at.
Underneath the Service, the ingress, and the sidecar, every request rides a plain TCP connection, and the
kernel keeps a state for each one that it will show you if you ask. Most of us never ask. We stay at
`kubectl logs` and the Grafana board, and when those look fine we're out of ideas.

This tutorial works through that incident one layer down. There are three usual suspects for "requests
that never arrive", and each one leaves a different fingerprint in TCP state:

| Suspect | What happens | Where it shows |
|---|---|---|
| The server can't keep up | Connections queue in the kernel and the app never picks them up | `ss -tln`, `nstat` |
| The app leaks connections | It stops closing sockets until it runs out of file descriptors | `ss` state counts |
| The middle remembers a pod that's gone | A NAT entry still points a connection at a backend that no longer exists | `conntrack` |

We'll reproduce each suspect on the playground and read it with `ss`, `nstat`, and `conntrack`, so you've
seen its fingerprint before you need it. At the end there's a service with the incident's symptoms and
code you haven't read. You diagnose it and fix it.

The playground is a small Kubernetes cluster. The first two suspects only need one Linux box, so run them
on `dev-machine`. The third one uses the cluster.

::remark-box
💡 This tutorial is a companion to [How Servers Work: A Hands-On Introduction to TCP Sockets](/tutorials/how-servers-work-tcp-sockets). That one builds a server from the socket calls up. This one assumes you know roughly what `listen()` and `accept()` do and spends its time on what the kernel shows you when they go wrong.
::


## Suspect 1: the server can't keep up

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
`SYN-ACK`, and it's waiting for the client's final `ACK`. Each entry is a lightweight **request socket** in
the `SYN-RECV` state, holding only what it needs to finish the handshake.

The **accept queue** holds connections whose handshake is done. These are full sockets in `ESTABLISHED`,
waiting for the program to call `accept()` and take them.

The part that matters for our incident: the kernel does the whole handshake on its own. The application
isn't involved until `accept()`. If the application is slow to call it, because every worker is busy or
stuck, connections pile up in the accept queue, and once it's full the kernel starts dropping new ones.

You can fake a slow server with one that never calls `accept()` at all. Reset `nstat`'s history so you only
see new counts, then start a listener with a backlog of 1:

```bash
nstat -n
python3 -c 'import socket, time
s = socket.socket(); s.bind(("127.0.0.1", 7070)); s.listen(1); time.sleep(3600)' &
```

Now send it four clients, one a second. Each one connects, sends a small HTTP request, and waits for an
answer:

```bash
for i in 1 2 3 4; do
  python3 -c 'import socket, sys, time
s = socket.socket(); start = time.time()
s.connect(("127.0.0.1", 7070))
print(f"client {sys.argv[1]}: connected after {time.time() - start:.1f}s", flush=True)
s.sendall(b"GET / HTTP/1.0\r\n\r\n"); s.recv(100)' $i &
  sleep 1
done
```

```text
client 1: connected after 0.0s
client 2: connected after 0.0s
```

Clients 3 and 4 never print anything. Look at all of them:

```bash
ss -tan '( sport = :7070 or dport = :7070 )'
nstat TcpExtListenOverflows TcpExtListenDrops
```

```text
State    Recv-Q Send-Q Local Address:Port  Peer Address:Port Process
LISTEN   2      1          127.0.0.1:7070       0.0.0.0:*
ESTAB    0      0          127.0.0.1:45202    127.0.0.1:7070
ESTAB    18     0          127.0.0.1:7070     127.0.0.1:45186
ESTAB    18     0          127.0.0.1:7070     127.0.0.1:45202
SYN-SENT 0      1          127.0.0.1:45218    127.0.0.1:7070
ESTAB    0      0          127.0.0.1:45186    127.0.0.1:7070
SYN-SENT 0      1          127.0.0.1:45214    127.0.0.1:7070
#kernel
TcpExtListenOverflows           6                  0.0
TcpExtListenDrops               6                  0.0
```

Because this is loopback, you see both ends of every connection. Take it a line at a time:

- **`LISTEN 2 1`**: on a listening socket, `Recv-Q` is how many connections wait in the accept queue and
  `Send-Q` is the backlog. Linux lets one more in than the backlog says, so 2 with a backlog of 1 means
  full.
- **`ESTAB 18` on port 7070**: the server's end of clients 1 and 2. The kernel finished their handshakes,
  received their 18-byte requests, and acknowledged them. The application never called `accept()`, so it
  has never seen these connections and never logged them.
- **`ESTAB 0` towards 7070**: the clients' ends of the same two connections. As far as they know, they're
  connected and the server is thinking.
- **`SYN-SENT`**: clients 3 and 4. The accept queue was full, so the kernel dropped their `SYN`s. They keep
  resending, waiting longer each time.
- **`ListenOverflows 6`**: every dropped `SYN` counts. On a real host, this counter going up is the
  clearest sign that an application isn't calling `accept()` fast enough.

There's the incident's "requests that never arrive". They did arrive, at the kernel, and they're sitting
in `Recv-Q` where the application never looked. A TCP health check only checks that a connection opens,
and the first two opened instantly. There's nothing in the application's logs, because the application
was never told.

::simple-task
---
:tasks: tasks
:name: verify_overflow
---
#active
Waiting for a client to hang in `SYN-SENT` on port 7070…

#completed
The accept queue is full and new clients can't get in.
::

Clean up when you're done. This kills every background job you started in this terminal:

```bash
kill $(jobs -p)
```

### When the last packet of the handshake goes missing

The overflow above stops clients before the handshake starts. A handshake can also stall halfway: the
client's final `ACK` leaves but never reaches the server, lost to a congested link or a firewall rule that
lets traffic through in one direction only. Then the two ends disagree about whether a connection exists.

A real handshake finishes in microseconds, so you can't run `ss` fast enough to catch one in `SYN-RECV`.
We have to hold it there. Add a firewall rule that drops the pure `ACK` going to port 8080:

```bash
sudo nft add table inet synlab
sudo nft add chain inet synlab out '{ type filter hook output priority 0; policy accept; }'
sudo nft add rule inet synlab out 'tcp dport 8080 tcp flags & (fin|syn|rst|ack) == ack drop'
```

The rule matches a segment whose only flag is `ACK`, so the opening `SYN` passes and the handshake begins,
but the final `ACK` that would complete it is dropped on the way out.

The server won't wait forever for that `ACK`. It resends its `SYN-ACK` with a doubling timeout (1s, 2s,
4s, ...), and after `net.ipv4.tcp_synack_retries` resends it drops the request socket. The default is 5,
which means the half-open connection is gone about a minute after you connect. Give yourself more time:

```bash
sudo sysctl -w net.ipv4.tcp_synack_retries=10
```

Now start a listener and connect to it once:

```bash
nc -l 127.0.0.1 8080 &
python3 -c 'import socket, time
s = socket.socket(); s.connect(("127.0.0.1", 8080)); print("client: connected"); time.sleep(600)' &
```

The client prints `client: connected`. Look at both ends:

```bash
ss -tano '( sport = :8080 or dport = :8080 )'
```

```text
State    Recv-Q Send-Q Local Address:Port  Peer Address:Port Process
LISTEN   0      1          127.0.0.1:8080       0.0.0.0:*
ESTAB    0      0          127.0.0.1:59506    127.0.0.1:8080
SYN-RECV 0      0          127.0.0.1:8080     127.0.0.1:59506 timer:(on,32sec,5)
```

The client side is `ESTAB`: it sent its `ACK`, so as far as it knows the connection is open. The server
side is `SYN-RECV`, the request socket still in the SYN queue. Its timer says the kernel has resent the
`SYN-ACK` five times and will try again in 32 seconds. I took this about half a minute after connecting.
Run `ss` again and watch the count go up.

Both ends are telling the truth. Each one only knows what reached it, and the last packet never crossed.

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

When you're done, remove the rule, put the retry count back, and stop the background jobs:

```bash
sudo nft delete table inet synlab
sudo sysctl -w net.ipv4.tcp_synack_retries=5
kill $(jobs -p)
```


## Suspect 2: the app leaks connections

Opening a connection takes three packets. Closing one takes four, and each side passes through its own
states on the way down.

::image-box
---
:src: __static__/teardown-states.png
:alt: 'TCP teardown: who ends up in CLOSE-WAIT and who ends up in TIME-WAIT.'
:max-width: 700px
---

_The side that closes first ends in TIME-WAIT. The side that is slow to close sits in CLOSE-WAIT._
::

Two of these states are the ones that pile up on a production host:

- **CLOSE-WAIT** is where a socket waits after the peer sent its `FIN`, until the application calls
  `close()`. The kernel can't finish the teardown on its own. A pile of `CLOSE-WAIT` sockets is almost
  always an application that leaks connections: the other side hung up, and the code never closed its end.
- **TIME-WAIT** is where the side that closed first ends up. Linux holds it for 60 seconds so late
  packets from the old connection can't be mistaken for a new one. Harmless one at a time. At high
  connection churn, thousands stack up and use up local ports.

Make a `CLOSE-WAIT` on purpose. Start a server that accepts one connection and then does nothing with it,
never reading and never closing:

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
FIN-WAIT-2 0      0          127.0.0.1:54810    127.0.0.1:9090
CLOSE-WAIT 3      0          127.0.0.1:9090     127.0.0.1:54810
```

The client is in `FIN-WAIT-2`: it sent its `FIN`, the server's kernel acknowledged it, and now the client
waits for a `FIN` back that will never come. The server is in `CLOSE-WAIT`, and its `Recv-Q` holds three
bytes: the two bytes of `hi` plus one for the `FIN`. This time the application did call `accept()`, but it
never read from the connection and never closed it, so the connection stays stuck for as long as the
process runs.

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

One stuck connection is harmless. Here's how a leak turns into the incident. Every leaked connection holds
a file descriptor, and a process has a limit on how many it can open (`ulimit -n`, or `LimitNOFILE` in a
systemd unit). When the process reaches it, `accept()` fails, the accept queue fills, and you're looking at
suspect 1's symptoms with a different cause. A restart closes every leaked descriptor at once, which is why
restarting helps for an hour.

So when the listener looks full, count states before you blame a slow server:

```bash
ss -tan | awk 'NR>1 {print $1}' | sort | uniq -c | sort -rn
```

A healthy host is mostly `ESTAB` with some `TIME-WAIT`. A `CLOSE-WAIT` count that keeps growing points at an
application that leaks connections. A huge `TIME-WAIT` count points at a client that opens a new
connection for every request instead of reusing one.

Stop the two background jobs before you move on:

```bash
kill $(jobs -p)
```


## Suspect 3: the middle remembers a pod that's gone

So far both ends were on one host. In Kubernetes they're usually in different pods, and there's a
translation step in the middle. The state machine doesn't change. The addresses do.

::image-box
---
:src: __static__/k8s-hop.png
:alt: 'A client pod reaches a backend pod through a kube-proxy conntrack DNAT hop.'
:max-width: 720px
---

_The handshake is the same. kube-proxy and conntrack rewrite the addresses in the middle._
::

A Service's ClusterIP isn't a real address. No process listens on it. `kube-proxy` has programmed NAT rules
on every node, so the first packet of a connection to the ClusterIP gets its destination rewritten to one
backend pod, and the kernel's `conntrack` table remembers that choice for every packet after it, replies
included.

The playground started a small echo service called `api` (three pods behind a Service) and a `client` pod
pinned to `node-01`:

```bash
kubectl get pods -o wide
kubectl get svc api
```

```text
NAME                   READY   STATUS    RESTARTS   AGE   IP           NODE        NOMINATED NODE   READINESS GATES
api-67dd4986fc-696qq   1/1     Running   0          6s    10.244.0.8   cplane-01   <none>           <none>
api-67dd4986fc-c9trl   1/1     Running   0          8s    10.244.2.6   node-02     <none>           <none>
api-67dd4986fc-vx5pq   1/1     Running   0          7s    10.244.1.8   node-01     <none>           <none>
client                 1/1     Running   0          8s    10.244.1.7   node-01     <none>           <none>
NAME   TYPE        CLUSTER-IP      EXTERNAL-IP   PORT(S)   AGE
api    ClusterIP   10.107.210.84   <none>        80/TCP    2m56s
```

Your IPs will be different. Open a **second terminal tab** on `dev-machine`, connect from the client pod to
the Service, and type `hello`. It comes back, because the backend echoes every line:

```bash
kubectl exec -it client -- nc api 80
```

```text
hello
hello
```

Leave that session open. Back in the first tab, look at the connection from the client's side. The client
image is BusyBox, which has `netstat` but not `ss`. The columns are the same:

```bash
kubectl exec client -- netstat -tn
```

```text
Active Internet connections (w/o servers)
Proto Recv-Q Send-Q Local Address           Foreign Address         State
tcp        0      0 10.244.1.7:45331        10.107.210.84:80        ESTABLISHED
```

The client thinks it's talking to the ClusterIP. The translation lives in `conntrack` on the client's node.
The playground installed `conntrack` on `node-01`, and you can reach it over SSH:

```bash
CLUSTER_IP=$(kubectl get svc api -o jsonpath='{.spec.clusterIP}')
ssh node-01 sudo conntrack -L -p tcp -d $CLUSTER_IP --state ESTABLISHED
```

```text
tcp      6 86396 ESTABLISHED src=10.244.1.7 dst=10.107.210.84 sport=45331 dport=80 src=10.244.1.8 dst=10.244.1.7 sport=8080 dport=45331 [ASSURED] mark=0 use=1
conntrack v1.4.8 (conntrack-tools): 1 flow entries have been shown.
```

Read the two halves. The first is what the client sent: to `10.107.210.84:80`. The second is what the
kernel expects back: replies from `10.244.1.8:8080`, the backend pod it picked. Mine happened to land on
the client's own node, and yours may be on another one. The translation is the same either way. The
`86396` is the number of seconds left before the entry expires if the connection goes quiet. `kube-proxy`
sets that timeout to 24 hours for established connections.

Find the pod with that IP and look from its side:

```bash
kubectl get pods -o wide | grep 10.244.1.8
kubectl exec api-67dd4986fc-vx5pq -- netstat -tn
```

```text
api-67dd4986fc-vx5pq   1/1     Running   0          24s   10.244.1.8   node-01     <none>           <none>
Active Internet connections (w/o servers)
Proto Recv-Q Send-Q Local Address           Foreign Address         State
tcp        0      0 ::ffff:10.244.1.8:8080  ::ffff:10.244.1.7:45331 ESTABLISHED
```

The backend's peer is the client pod, and the ClusterIP appears nowhere, because the destination was
rewritten before the packet arrived. (The `::ffff:` prefix is how an IPv6 socket shows an IPv4 address.)
One connection, two views, joined by a `conntrack` entry.

::simple-task
---
:tasks: tasks
:name: verify_nat_hop
---
#active
Waiting for an open connection to the `api` Service to show up in conntrack on `node-01`…

#completed
You can see the same connection from the client, the backend, and the NAT table in between.
::

Now do what a rollout does to that backend: delete the pod that `conntrack` named (use your pod's name).
Keep the `nc` session open in the other tab.

```bash
kubectl delete pod api-67dd4986fc-vx5pq
```

Check the client again, then `conntrack`, then the Service's current endpoints:

```bash
kubectl exec client -- netstat -tn
ssh node-01 sudo conntrack -L -p tcp -d $CLUSTER_IP
kubectl get endpointslices -l kubernetes.io/service-name=api
```

```text
Active Internet connections (w/o servers)
Proto Recv-Q Send-Q Local Address           Foreign Address         State
tcp        0      0 10.244.1.7:45331        10.107.210.84:80        CLOSE_WAIT
tcp      6 3598 CLOSE_WAIT src=10.244.1.7 dst=10.107.210.84 sport=45331 dport=80 src=10.244.1.8 dst=10.244.1.7 sport=8080 dport=45331 [ASSURED] mark=0 use=1
conntrack v1.4.8 (conntrack-tools): 1 flow entries have been shown.
NAME        ADDRESSTYPE   PORTS   ENDPOINTS                          AGE
api-wd8pk   IPv4          8080    10.244.2.6,10.244.0.8,10.244.1.9   3m14s
```

The old pod closed its end on the way out and sent a `FIN`. Your `nc` never closed its own end, so the
client's socket sits in `CLOSE_WAIT`. That's
suspect 2, on the client side this time. The `conntrack` entry still points at `10.244.1.8`, which is no
longer in the Service's endpoints. The Deployment replaced the pod with `10.244.1.9`, but this connection
will never go there.

Now type `again` in the `nc` tab. Nothing comes back. Look at the client:

```bash
kubectl exec client -- netstat -tn
```

```text
Active Internet connections (w/o servers)
Proto Recv-Q Send-Q Local Address           Foreign Address         State
tcp        0      6 10.244.1.7:45331        10.107.210.84:80        CLOSE_WAIT
```

`Send-Q 6` is your six bytes (`again` and the newline), sent and never acknowledged. The kernel keeps
resending them to a pod IP with nothing behind it. An application doing this would see a timeout, with
nothing about it in the backend's logs, because no backend ever got the request.

Connection pools do what `nc` did here. A pool holds idle connections without reading from them, and it
only finds out the server is gone when it sends the next request down one. So connections that worked
before a rollout can time out after it, and `conntrack` is where you see which backend they're still
pointed at.

::simple-task
---
:tasks: tasks
:name: verify_stale_backend
---
#active
Waiting for the client to hold a connection whose backend pod is gone…

#completed
The client is in CLOSE_WAIT, and conntrack still points it at a pod that no longer exists.
::

Press `Ctrl+C` in the `nc` tab when you're done.


## Back to the incident

The playground has one more service, on `dev-machine`. `orders` is a small HTTP API, and `orders-clients`
is the traffic in front of it: users asking for `/` about once a second, and a load balancer's TCP health
check four times a second. It runs directly on `dev-machine`, not in the cluster, so `ss` sees its sockets
without you having to step into a pod's network namespace. Start both:

```bash
sudo systemctl start orders orders-clients
curl -m 5 localhost:8000
```

The first `curl` answers. Give it a couple of minutes and try again:

```bash
curl -m 5 localhost:8000
journalctl -u orders-clients -n 5
journalctl -u orders -n 5
```

The users are timing out, and the service's own log has gone quiet: the last request it logged was a
while ago. Green process, requests that never arrive. It's the incident, on one machine.

Your job is to find which suspect this is, find the cause in `~/orders/server.py`, and fix it so it stays
fixed. A restart alone won't pass. The check waits until `orders` has run for 30 seconds under traffic.
There's no Service in the path, so `conntrack` is out. Start with what you used for the first two suspects:

```bash
ss -tln 'sport = :8000'
nstat -az TcpExtListenOverflows
ss -tan '( sport = :8000 or dport = :8000 )' | awk 'NR>1 {print $1}' | sort | uniq -c | sort -rn
```

::hint-box
---
:summary: Hint 1: what the listener says
---
The `LISTEN` line shows `Recv-Q` one above `Send-Q`: the accept queue is full, and `ListenOverflows` keeps
climbing. That's suspect 1's fingerprint. But is the service slow, or is something stopping it from
calling `accept()`? Look at the state counts before you decide.
::

::hint-box
---
:summary: Hint 2: what the state counts say
---
Hundreds of `CLOSE-WAIT` sockets on port 8000. (The `FIN-WAIT-2` ones are the other half of the same
connections: the health checker's side, waiting for a `FIN` that never comes.) Find out who owns them and
how many descriptors that process has:

```bash
ss -tanp state close-wait 'sport = :8000' | head -5
pid=$(systemctl show -p MainPID --value orders)
ls /proc/$pid/fd | wc -l
grep 'open files' /proc/$pid/limits
```

The process is at its limit. It can't `accept()` anything new, so the queue fills.
::

::hint-box
---
:summary: Hint 3: where the close() goes missing
---
Open `~/orders/server.py` and follow `handle()` down every path. One path returns without calling
`close()`, and the connection stays in `open_conns` forever. Which client takes that path four times a
second? Raising `LimitNOFILE` only buys time. Make sure every path closes the connection, then
`sudo systemctl restart orders`.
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


## Related on iximiuz Labs

- [How Servers Work: A Hands-On Introduction to TCP Sockets](/tutorials/how-servers-work-tcp-sockets). The companion to this tutorial. It builds a server from the socket calls up.
- [Write a TCP Echo Server From Scratch](/challenges/write-tcp-echo-server). Put the socket workflow into your own hands.

## References

- [ss(8) manual page](https://man7.org/linux/man-pages/man8/ss.8.html)
- [TCP states and the connection lifecycle (RFC 9293)](https://www.rfc-editor.org/rfc/rfc9293)
- [conntrack-tools documentation](https://conntrack-tools.netfilter.org/)
- [THE TCP RCE, Hyunwoo Kim](https://v4bel.github.io/linux/2026/12/24/the-tcp-rce.html). A 2026 kernel bug in the request-socket phase you froze with `SYN-RECV`.
