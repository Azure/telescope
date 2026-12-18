"""Capture Azure Disk controller evidence from bootstrap through cleanup."""

import gzip
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event

from kubernetes.client import CustomObjectsApi
from kubernetes.client.exceptions import ApiException

from utils.logger_config import get_logger

logger = get_logger(__name__)
SELECTOR = "app=csi-azuredisk-controller"
SPAN = re.compile(
    r'otel trace span.*span="(?:[^"]*/)?(?:CreateVolume|ControllerPublishVolume|'
    r'CreateManagedDisk|AttachDisk)".*traceID="[0-9a-f]{32}".*spanID="[0-9a-f]{16}"'
)


class ControllerMonitor:
    def __init__(self, kube, directory, report):
        self.api = kube.api
        self.metrics = CustomObjectsApi()
        self.directory = directory
        self.report = report
        self.stop = Event()
        self.span = Event()
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.last_line = {}
        self.seen = set()

    def start(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        self.worker = self.pool.submit(self._run)

    def _run(self):
        while not self.stop.is_set():
            self.sample()
            self.stop.wait(15)
        self.sample()

    def check(self):
        if self.worker.done():
            self.worker.result()
        if self.seen:
            raise RuntimeError("Controller OOMKilled; see controller-events.jsonl")

    def require_span(self):
        for _ in range(12):
            self.check()
            if self.report.get("controller_otel_enabled") is False:
                return
            if self.span.wait(5):
                self.report["controller_span_verified"] = True
                return
        raise RuntimeError("No Azure Disk create/attach otel trace span after bootstrap")

    def finish(self):
        self.stop.set()
        self.pool.shutdown(wait=True)
        self.report["controller_oom_count"] = len(self.seen)
        if self.worker.exception() or self.seen:
            self.report.update(result="failure", controller_error=str(
                self.worker.exception() or "Controller OOMKilled"))
            self.check()

    def record(self, event):
        with (self.directory / "controller-events.jsonl").open("a", encoding="utf-8") as out:
            out.write(json.dumps(event, default=str) + "\n")

    def sample(self):
        pods = self.api.list_namespaced_pod(
            "kube-system", label_selector=SELECTOR, _request_timeout=15
        ).items
        if not pods:
            raise RuntimeError("No Azure Disk controller pods found")
        stages = self.report["stages"]
        context = {"observed_at": datetime.now(timezone.utc).isoformat(),
                   "requested_pods": stages[-1]["replicas"] if stages else 0}
        for pod in pods:
            name = pod.metadata.name
            driver = next(c for c in pod.spec.containers if c.name == "azuredisk")
            env = {entry.name: entry.value for entry in driver.env or []}
            tracing = "--enable-otel-tracing=true" in (driver.args or [])
            if not tracing and "--enable-otel-tracing=false" not in (driver.args or []):
                raise RuntimeError(f"{name}: missing controller tracing flag")
            if self.report.setdefault("controller_otel_enabled", tracing) != tracing:
                raise RuntimeError(f"{name}: inconsistent controller tracing flags")
            if tracing and (
                    env.get("OTEL_EXPORTER_OTLP_ENDPOINT")
                    or env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
                    or env.get("OTEL_TRACES_EXPORTER", "klog") != "klog"):
                raise RuntimeError(f"{name}: expected controller klog-only tracing")
            for status in pod.status.container_statuses or []:
                for state in (status.last_state, status.state):
                    ended = state and state.terminated
                    if not ended or ended.reason != "OOMKilled":
                        continue
                    key = (pod.metadata.uid, status.name, ended.finished_at)
                    if key in self.seen:
                        continue
                    self.seen.add(key)
                    self.record(dict(context, pod=name, container=status.name,
                                     restarts=status.restart_count, termination=ended.to_dict()))
                    try:
                        logs = self.api.read_namespaced_pod_log(
                            name, "kube-system", container=status.name, timestamps=True,
                            previous=state is status.last_state, _request_timeout=20)
                        path = self.directory / f"{name}-{status.name}-{len(self.seen)}.log"
                        path.write_text(logs, encoding="utf-8")
                    except ApiException as error:
                        logger.warning("Could not capture terminated container logs: %s", error)
            if tracing:
                self.capture_spans(name)
        try:
            metrics = self.metrics.list_namespaced_custom_object(
                "metrics.k8s.io", "v1beta1", "kube-system", "pods",
                label_selector=SELECTOR, _request_timeout=15)
            for item in metrics["items"]:
                self.record(dict(context, pod=item["metadata"]["name"],
                                 timestamp=item["timestamp"], containers=item["containers"]))
        except ApiException as error:
            logger.warning("Controller metrics unavailable: %s", error)
            self.record(dict(context, metrics_error=error.status))

    def capture_spans(self, name):
        logs = self.api.read_namespaced_pod_log(
            name, "kube-system", container="azuredisk", timestamps=True,
            since_seconds=60, _request_timeout=20)
        with gzip.open(self.directory / "controller-otel-spans.log.gz", "at", encoding="utf-8") as out:
            for line in logs.splitlines():
                if "otel trace span" not in line:
                    continue
                timestamp = line.split(" ", 1)[0]
                if timestamp <= self.last_line.get(name, ""):
                    continue
                self.last_line[name] = timestamp
                out.write(f"{name} {line}\n")
                if SPAN.search(line):
                    self.span.set()
