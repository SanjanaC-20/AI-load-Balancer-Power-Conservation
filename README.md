# Eco Power-Aware Load Balancer

A runnable prototype of an energy-aware cloud load balancer.

## What it does

Instead of classic round-robin routing, the balancer continuously evaluates each
healthy backend using:

- response latency
- CPU utilization
- estimated power consumption
- active request count

It then sends the next request to the backend with the lowest combined cost.

### Score

Lower is better:

`score = 0.30*latency + 0.25*CPU + 0.35*power + 0.10*active_requests`

The weights can be changed in `EcoLoadBalancer(...)`.

## Important deployment note

The included power model is a practical prototype. A real cloud deployment should
replace `_backend_cpu_estimate()` with metrics from Prometheus/node-exporter or the
cloud provider's monitoring API.

If Linux RAPL is available on the machine running the balancer, the program attempts
to use package energy readings as a power signal. That measurement is host-level,
not per-container/per-VM.

## Run

### 1. Install dependency

```bash
python -m pip install -r requirements.txt
```

### 2. Start two simple backend servers

Open terminal 1:

```bash
python -m http.server 9001
```

Open terminal 2:

```bash
python -m http.server 9002
```

The demo servers do not provide `/health`, so for the health-check demo use the
included `demo_backend.py` instead.

### 3. Start demo backends

```bash
python demo_backend.py --port 9001 --name backend-A
python demo_backend.py --port 9002 --name backend-B
```

### 4. Start the load balancer

```bash
python app.py --port 8080 \
  --backend http://127.0.0.1:9001 \
  --backend http://127.0.0.1:9002
```

Windows PowerShell:

```powershell
python app.py --port 8080 --backend http://127.0.0.1:9001 --backend http://127.0.0.1:9002
```

### 5. Test

```bash
curl http://127.0.0.1:8080/
```

Check the live decision metrics:

```bash
curl http://127.0.0.1:8080/lb-status
```

Run multiple requests:

```bash
for i in {1..20}; do curl -s http://127.0.0.1:8080/; echo; done
```

## Cloud architecture

Client
  |
  v
[Eco Power-Aware Load Balancer]
  |
  +----> VM/Container A
  |
  +----> VM/Container B
  |
  +----> VM/Container C
           ^
           |
     CPU / latency / power metrics

For production, put the balancer behind a cloud network load balancer or expose it
through a secure ingress, and collect backend metrics centrally.

## Efficiency ideas for a production version

1. Scale down idle instances after a sustained low-load window.
2. Consolidate traffic onto fewer instances when latency/SLA allows it.
3. Wake sleeping instances before existing nodes become overloaded.
4. Add cloud-specific power/energy telemetry.
5. Use separate weights for latency-sensitive and batch workloads.
6. Add TLS, authentication, retries, circuit breakers and request timeouts.
7. Export Prometheus metrics for power, requests, latency and routing decisions.

## Research/college project angle

You can compare:

- Round Robin
- Least Connections
- Least Response Time
- Power-Aware Least-Cost (this project)

Measure:

- average response time
- throughput
- CPU utilization
- estimated joules/request
- number of active instances
- SLA violations

The key objective is to minimize energy per successful request while keeping
latency and throughput within an acceptable SLA.
