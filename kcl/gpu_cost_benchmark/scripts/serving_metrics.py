"""Stream one-second samples from inside a single-GPU vLLM serving container."""

import csv
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from http.client import HTTPException
from urllib.request import urlopen


GAUGE = re.compile(r'^vllm:num_requests_(waiting|running)(?:\{.*\})?\s+(\S+)')


def queues(port):
    counts = {}
    with urlopen(f"http://127.0.0.1:{port}/metrics", timeout=1) as response:
        for line in response:
            match = GAUGE.match(line.decode())
            if match:
                key, value = match.groups()
                counts[key] = counts.get(key, 0) + float(value)
    if not counts:
        raise ValueError("vLLM request gauges not found")
    return counts


def sample(ports):
    writer = csv.writer(sys.stdout)
    writer.writerow(("utc", "gpu_util_pct", "gpu_memory_used_mib", "requests_waiting",
                     "requests_running", "gpu_error", "queue_error"))
    until = time.monotonic() + 7200
    while time.monotonic() < until:
        start = time.monotonic()
        utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        util = memory = gpu_error = queue_error = ""
        try:
            output = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used",
                 "--format=csv,noheader,nounits"], text=True, timeout=1,
                stderr=subprocess.DEVNULL)
            util, memory = map(int, output.strip().split(","))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            gpu_error = type(exc).__name__
        counts = {}
        for port in ports:
            try:
                counts = queues(port)
                queue_error = "" if len(counts) == 2 else "missing gauge"
                ports = [port]  # Avoid probing unused ports on subsequent samples.
                break
            except (OSError, ValueError, HTTPException) as exc:
                queue_error = type(exc).__name__
        writer.writerow((utc, util, memory, counts.get("waiting"), counts.get("running"),
                         gpu_error, queue_error))
        sys.stdout.flush()
        time.sleep(max(0, 1 - (time.monotonic() - start)))


if __name__ == "__main__":
    sample(list(dict.fromkeys([*map(int, sys.argv[1:]), 8000])))
