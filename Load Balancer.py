#!/usr/bin/env python3
"""
Eco Power-Aware Load Balancer
- Health-checks backend servers.
- Scores servers using latency, CPU utilization, active requests and estimated power.
- Routes each request to the lowest-cost healthy backend.
- Uses an EWMA latency estimate to avoid reacting too aggressively to one slow request.
- Runs with only Python standard library + psutil.
"""

import argparse
import http.client
import json
import math
import os
import socket
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psutil


@dataclass
class Backend:
    url: str
    weight: float = 1.0
    healthy: bool = False
    latency_ms: float = 100.0
    ewma_latency_ms: float = 100.0
    cpu_percent: float = 0.0
    active: int = 0
    estimated_power_w: float = 0.0
    last_check: float = 0.0
    failures: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self):
        p = urllib.parse.urlparse(self.url)
        self.scheme = p.scheme or "http"
        self.host = p.hostname
        self.port = p.port or (443 if self.scheme == "https" else 80)
        self.base_path = p.path.rstrip("/")


class PowerEstimator:
    """
    Estimates server power from CPU utilization.

    If Linux RAPL is available, it is used to measure package energy between
    samples. Otherwise a configurable CPU-based model is used.

    The fallback is an estimate, not a physical power measurement.
    """

    def __init__(self, idle_w=35.0, max_w=120.0):
        self.idle_w = idle_w
        self.max_w = max_w
        self.prev_energy = {}
        self.prev_time = {}

    def estimate(self, backend_id, cpu_percent):
        # Optional RAPL support.
        rapl = self._rapl_power(backend_id)
        if rapl is not None:
            return rapl

        # Smooth nonlinear model: CPU utilization increases power,
        # while keeping idle machines attractive.
        u = max(0.0, min(100.0, cpu_percent)) / 100.0
        return self.idle_w + (self.max_w - self.idle_w) * (0.25 * u + 0.75 * u ** 1.7)

    def _rapl_power(self, backend_id):
        # We intentionally use the host's package energy only as a fallback
        # measurement for the whole machine. It is not per-backend power.
        if not os.path.exists("/sys/class/powercap"):
            return None

        files = []
        for base, _, names in os.walk("/sys/class/powercap"):
            if "energy_uj" in names:
                files.append(os.path.join(base, "energy_uj"))
        if not files:
            return None

        path = files[0]
        try:
            now = time.monotonic()
            energy = int(Path(path).read_text().strip())
            key = "host"
            if key not in self.prev_energy:
                self.prev_energy[key] = energy
                self.prev_time[key] = now
                return None

            de = energy - self.prev_energy[key]
            dt = now - self.prev_time[key]
            self.prev_energy[key] = energy
            self.prev_time[key] = now

            # Handle common RAPL wraparound.
            if de < 0:
                de += 2**32
            if dt <= 0:
                return None

            # microjoules / seconds => watts
            return de / 1_000_000.0 / dt
        except (OSError, ValueError):
            return None


class EcoLoadBalancer:
    def __init__(
        self,
        backends,
        latency_weight=0.30,
        cpu_weight=0.25,
        power_weight=0.35,
        active_weight=0.10,
        ewma_alpha=0.25,
        health_interval=3.0,
    ):
        self.backends = backends
        self.latency_weight = latency_weight
        self.cpu_weight = cpu_weight
        self.power_weight = power_weight
        self.active_weight = active_weight
        self.ewma_alpha = ewma_alpha
        self.health_interval = health_interval
        self.estimator = PowerEstimator()
        self.started = time.time()
        self.total_requests = 0
        self.total_energy_proxy = 0.0
        self.lock = threading.Lock()

    def start(self):
        threading.Thread(target=self._health_loop, daemon=True).start()

    def _health_loop(self):
        while True:
            for b in self.backends:
                self._check_backend(b)
            time.sleep(self.health_interval)

    def _check_backend(self, b):
        start = time.perf_counter()
        conn = None
        try:
            path = (b.base_path or "") + "/health"
            if b.scheme == "https":
                conn = http.client.HTTPSConnection(b.host, b.port, timeout=1.5)
            else:
                conn = http.client.HTTPConnection(b.host, b.port, timeout=1.5)
            conn.request("GET", path)
            resp = conn.getresponse()
            resp.read(256)
            latency = (time.perf_counter() - start) * 1000
            ok = 200 <= resp.status < 500

            with b.lock:
                b.healthy = ok
                b.latency_ms = latency
                b.ewma_latency_ms = (
                    self.ewma_alpha * latency
                    + (1 - self.ewma_alpha) * b.ewma_latency_ms
                )
                b.cpu_percent = self._backend_cpu_estimate(b)
                b.estimated_power_w = self.estimator.estimate(id(b), b.cpu_percent)
                b.last_check = time.time()
                b.failures = 0 if ok else b.failures + 1
        except Exception:
            with b.lock:
                b.healthy = False
                b.failures += 1
                b.last_check = time.time()
        finally:
            if conn:
                conn.close()

    def _backend_cpu_estimate(self, b):
        # For a real deployment, replace this with node-exporter/cloud metrics.
        # Locally, psutil reports this load balancer host's CPU.
        try:
            return psutil.cpu_percent(interval=0.02)
        except Exception:
            return 50.0

    def choose_backend(self):
        healthy = [b for b in self.backends if b.healthy]
        if not healthy:
            return None

        max_latency = max((b.ewma_latency_ms for b in healthy), default=1.0)
        max_power = max((b.estimated_power_w for b in healthy), default=1.0)
        max_active = max((b.active for b in healthy), default=1)

        def norm(value, maximum):
            return value / maximum if maximum > 0 else 0.0

        scored = []
        for b in healthy:
            latency = norm(b.ewma_latency_ms, max_latency)
            cpu = max(0.0, min(1.0, b.cpu_percent / 100.0))
            power = norm(b.estimated_power_w, max_power)
            active = norm(b.active, max_active)

            # Lower is better.
            score = (
                self.latency_weight * latency
                + self.cpu_weight * cpu
                + self.power_weight * power
                + self.active_weight * active
            ) / max(b.weight, 0.01)

            scored.append((score, b))

        scored.sort(key=lambda x: x[0])
        return scored[0][1]

    def forward(self, backend, method, path, headers, body):
        with backend.lock:
            backend.active += 1

        start = time.perf_counter()
        conn = None
        try:
            if backend.scheme == "https":
                conn = http.client.HTTPSConnection(backend.host, backend.port, timeout=15)
            else:
                conn = http.client.HTTPConnection(backend.host, backend.port, timeout=15)

            # Strip hop-by-hop headers.
            skip = {
                "connection", "keep-alive", "proxy-authenticate",
                "proxy-authorization", "te", "trailers",
                "transfer-encoding", "upgrade", "host"
            }
            out_headers = {
                k: v for k, v in headers.items()
                if k.lower() not in skip
            }
            out_headers["X-Eco-Load-Balancer"] = "power-aware"

            target = backend.base_path + path
            conn.request(method, target, body=body, headers=out_headers)
            resp = conn.getresponse()
            data = resp.read()

            latency = (time.perf_counter() - start) * 1000
            with backend.lock:
                backend.latency_ms = latency
                backend.ewma_latency_ms = (
                    self.ewma_alpha * latency
                    + (1 - self.ewma_alpha) * backend.ewma_latency_ms
                )

            with self.lock:
                self.total_requests += 1
                # A lightweight energy proxy: power * request duration.
                self.total_energy_proxy += backend.estimated_power_w * (latency / 1000.0)

            return resp.status, resp.reason, resp.getheaders(), data

        finally:
            with backend.lock:
                backend.active = max(0, backend.active - 1)
            if conn:
                conn.close()

    def status(self):
        result = []
        for b in self.backends:
            with b.lock:
                result.append({
                    "url": b.url,
                    "healthy": b.healthy,
                    "latency_ms": round(b.latency_ms, 2),
                    "ewma_latency_ms": round(b.ewma_latency_ms, 2),
                    "cpu_percent": round(b.cpu_percent, 2),
                    "active_requests": b.active,
                    "estimated_power_w": round(b.estimated_power_w, 2),
                    "failures": b.failures,
                })
        return {
            "algorithm": "Power-Aware Least-Cost",
            "requests": self.total_requests,
            "energy_proxy_joules": round(self.total_energy_proxy, 3),
            "uptime_seconds": round(time.time() - self.started, 1),
            "backends": result,
        }


class Handler(BaseHTTPRequestHandler):
    lb = None

    def log_message(self, fmt, *args):
        # Compact logs.
        print(f"[LB] {self.address_string()} - {fmt % args}")

    def do_GET(self):
        if self.path == "/lb-status":
            self._json(200, self.lb.status())
            return

        backend = self.lb.choose_backend()
        if backend is None:
            self._json(503, {"error": "No healthy backend available"})
            return

        try:
            status, reason, headers, data = self.lb.forward(
                backend, "GET", self.path, self.headers, None
            )
            self._send_response(status, reason, headers, data, backend)
        except Exception as e:
            with backend.lock:
                backend.healthy = False
            self._json(502, {"error": "Backend request failed", "backend": backend.url, "detail": str(e)})

    def do_POST(self):
        backend = self.lb.choose_backend()
        if backend is None:
            self._json(503, {"error": "No healthy backend available"})
            return

        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else None
        try:
            status, reason, headers, data = self.lb.forward(
                backend, "POST", self.path, self.headers, body
            )
            self._send_response(status, reason, headers, data, backend)
        except Exception as e:
            with backend.lock:
                backend.healthy = False
            self._json(502, {"error": "Backend request failed", "detail": str(e)})

    def _send_response(self, status, reason, headers, data, backend):
        self.send_response(status, reason)
        for k, v in headers:
            if k.lower() in {"connection", "transfer-encoding", "content-length"}:
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Selected-Backend", backend.url)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status, obj):
        data = json.dumps(obj, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def parse_backends(values):
    result = []
    for item in values:
        # URL or URL=weight
        if "=" in item:
            url, weight = item.rsplit("=", 1)
            result.append(Backend(url=url, weight=float(weight)))
        else:
            result.append(Backend(url=item))
    return result


def main():
    parser = argparse.ArgumentParser(description="Eco Power-Aware Cloud Load Balancer")
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--backend",
        action="append",
        required=True,
        help="Backend URL, e.g. http://127.0.0.1:9001 (optional =weight)",
    )
    args = parser.parse_args()

    backends = parse_backends(args.backend)
    lb = EcoLoadBalancer(backends)
    Handler.lb = lb
    lb.start()

    server = ThreadingHTTPServer((args.listen, args.port), Handler)
    print(f"Eco load balancer listening on http://{args.listen}:{args.port}")
    print("Status endpoint: /lb-status")
    print("Backends:")
    for b in backends:
        print(f"  - {b.url}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
