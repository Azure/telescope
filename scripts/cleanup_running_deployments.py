"""Best-effort cleanup of this run's single-Pod CL2 Deployments."""

import argparse
import collections
import logging
import queue
import re
import signal
import threading
import time

from kubernetes import client, config, watch
from kubernetes.client.exceptions import ApiException
from urllib3.exceptions import HTTPError


LOG = logging.getLogger(__name__)
REQUEST_TIMEOUT = (5, 15)
RUN_LABEL = "telescope-run"


def controller_owner(metadata, kind):
    return next(
        (owner for owner in metadata.owner_references or []
         if owner.controller and owner.kind == kind),
        None,
    )


class DeleteLimiter:
    def __init__(self, qps, stop):
        self.interval = 1 / qps
        self.stop = stop
        self.lock = threading.Lock()
        self.next_request = 0.0

    def wait(self):
        with self.lock:
            if self.stop.wait(max(0, self.next_request - time.monotonic())):
                return False
            self.next_request = time.monotonic() + self.interval
            return True


class DeploymentCleanup:
    def __init__(self, core, apps, run_id, delete_qps, workers=64, queue_size=4096):
        self.core = core
        self.apps = apps
        self.run_id = run_id
        self.workers = workers
        self.selector = f"{RUN_LABEL}={run_id},group=load"
        self.stop = threading.Event()
        self.failed = threading.Event()
        self.limiter = DeleteLimiter(delete_qps, self.stop)
        self.pending = set()
        self.lock = threading.Lock()
        self.queue = queue.Queue(maxsize=queue_size)
        self.counts = collections.Counter()

    def count(self, name):
        with self.lock:
            self.counts[name] += 1

    def matches(self, metadata):
        labels = metadata.labels or {}
        return (
            labels.get(RUN_LABEL) == self.run_id
            and labels.get("group") == "load"
            and not metadata.deletion_timestamp
        )

    def enqueue(self, pod):
        if (
            pod.status.phase != "Running"
            or not self.matches(pod.metadata)
            or controller_owner(pod.metadata, "ReplicaSet") is None
        ):
            return
        key = (pod.metadata.namespace, pod.metadata.name, pod.metadata.uid)
        with self.lock:
            if key in self.pending:
                return
            try:
                self.queue.put_nowait(key)
            except queue.Full:
                self.counts["queue_full"] += 1
                return
            self.pending.add(key)

    def delete_for_pod(self, namespace, name, uid):
        # Re-read before deletion; a queued Pod may have disappeared or changed phase.
        pod = self.core.read_namespaced_pod(
            name, namespace, _request_timeout=REQUEST_TIMEOUT,
        )
        if pod.metadata.uid != uid or pod.status.phase != "Running" or not self.matches(pod.metadata):
            return
        replica_set_owner = controller_owner(pod.metadata, "ReplicaSet")
        if replica_set_owner is None:
            return
        replica_set = self.apps.read_namespaced_replica_set(
            replica_set_owner.name, namespace, _request_timeout=REQUEST_TIMEOUT,
        )
        if replica_set.metadata.uid != replica_set_owner.uid or not self.matches(replica_set.metadata):
            return
        owner = controller_owner(replica_set.metadata, "Deployment")
        if owner is None:
            return
        deployment = self.apps.read_namespaced_deployment(
            owner.name, namespace, _request_timeout=REQUEST_TIMEOUT,
        )
        if deployment.metadata.uid != owner.uid or not self.matches(deployment.metadata):
            return
        if deployment.spec.replicas != 1:
            self.count("unsupported_replicas")
            return
        if not self.limiter.wait():
            return
        self.apps.delete_namespaced_deployment(
            owner.name,
            namespace,
            body=client.V1DeleteOptions(
                propagation_policy="Background",
                preconditions=client.V1Preconditions(
                    uid=owner.uid,
                    resource_version=deployment.metadata.resource_version,
                ),
            ),
            _request_timeout=REQUEST_TIMEOUT,
        )
        self.count("delete_accepted")

    def worker(self):
        while not self.stop.is_set():
            try:
                key = self.queue.get(timeout=1)
            except queue.Empty:
                continue
            try:
                for attempt in range(3):
                    try:
                        self.delete_for_pod(*key)
                        break
                    except ApiException as error:
                        if error.status == 404:
                            break
                        self.count("api_errors")
                        LOG.warning("Cleanup %s attempt %s: %s", key, attempt + 1, error)
                        if error.status in (401, 403):
                            self.failed.set()
                            self.stop.set()
                            break
                        if error.status not in (409, 429, 500, 502, 503, 504):
                            break
                    except HTTPError as error:
                        self.count("transport_errors")
                        LOG.warning("Cleanup transport error for %s: %s", key, error)
                    if self.stop.wait(2 ** attempt):
                        break
            except Exception:
                LOG.exception("Cleanup worker failed for %s", key)
                self.failed.set()
                self.stop.set()
                raise
            finally:
                with self.lock:
                    self.pending.discard(key)
                self.queue.task_done()

    def list_running_pods(self):
        continuation = None
        resource_version = None
        while not self.stop.is_set():
            page = self.core.list_pod_for_all_namespaces(
                label_selector=self.selector,
                field_selector="status.phase=Running",
                limit=500,
                _continue=continuation,
                _request_timeout=REQUEST_TIMEOUT,
            )
            resource_version = page.metadata.resource_version
            for pod in page.items:
                self.enqueue(pod)
            continuation = page.metadata._continue
            if not continuation:
                break
        return resource_version

    def report(self):
        with self.lock:
            counts = dict(self.counts)
            pending = len(self.pending)
        LOG.info("Cleanup totals=%s pending=%s queued=%s", counts, pending, self.queue.qsize())
        if counts.get("queue_full") or counts.get("unsupported_replicas"):
            LOG.warning(
                "Cleanup is best-effort: queue overflow or unsupported workloads occurred; "
                "periodic relists revisit skipped Running Pods. Storage/capacity is not bounded."
            )

    def run(self):
        threads = [
            threading.Thread(target=self.worker, daemon=True)
            for _ in range(self.workers)
        ]
        for thread in threads:
            thread.start()
        try:
            while not self.stop.is_set():
                stream = watch.Watch()
                try:
                    resource_version = self.list_running_pods()
                    if self.stop.is_set():
                        break
                    LOG.info("Cleanup watching selector=%s resourceVersion=%s", self.selector, resource_version)
                    for event in stream.stream(
                        self.core.list_pod_for_all_namespaces,
                        label_selector=self.selector,
                        field_selector="status.phase=Running",
                        resource_version=resource_version,
                        timeout_seconds=30,
                        _request_timeout=(5, 40),
                    ):
                        if self.stop.is_set():
                            break
                        if event["type"] in ("ADDED", "MODIFIED"):
                            self.enqueue(event["object"])
                except ApiException as error:
                    self.count("watch_errors")
                    LOG.warning("Cleanup LIST/WATCH failed: %s", error)
                    if error.status in (401, 403) or (
                        error.status not in (410, 429) and not 500 <= error.status < 600
                    ):
                        raise
                    self.stop.wait(5)
                except HTTPError as error:
                    self.count("watch_errors")
                    LOG.warning("Cleanup LIST/WATCH transport failure: %s", error)
                    self.stop.wait(5)
                finally:
                    stream.stop()
                    self.report()
            if self.failed.is_set():
                raise RuntimeError("Cleanup worker failed; see preceding error logs")
        finally:
            self.stop.set()
            for thread in threads:
                thread.join(timeout=20)
            self.report()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--delete-qps", type=float, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?", args.run_id):
        parser.error("--run-id must be a nonempty Kubernetes label value")
    if not 0 < args.delete_qps <= 10000:
        parser.error("--delete-qps must be positive and at most 10000")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config.load_kube_config()
    configuration = client.Configuration.get_default_copy()
    configuration.retries = 0
    configuration.connection_pool_maxsize = 64
    with client.ApiClient(configuration) as api:
        cleanup = DeploymentCleanup(
            client.CoreV1Api(api),
            client.AppsV1Api(api),
            args.run_id,
            args.delete_qps,
        )
        signal.signal(signal.SIGTERM, lambda *_: cleanup.stop.set())
        signal.signal(signal.SIGINT, lambda *_: cleanup.stop.set())
        cleanup.run()


if __name__ == "__main__":
    main()
