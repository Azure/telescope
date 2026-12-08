"""Focused tests for run-scoped best-effort Deployment cleanup."""

import queue
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kubernetes.client.exceptions import ApiException

from cleanup_running_deployments import DeleteLimiter, DeploymentCleanup


def metadata(name, uid, owner=None, run_id="run-1"):
    return SimpleNamespace(
        name=name,
        namespace="test-ns",
        uid=uid,
        labels={"group": "load", "telescope-run": run_id},
        deletion_timestamp=None,
        resource_version="123",
        owner_references=[owner] if owner else [],
    )


def owner(kind, name, uid):
    return SimpleNamespace(kind=kind, name=name, uid=uid, controller=True)


class TestDeploymentCleanup(unittest.TestCase):
    def setUp(self):
        self.pod = SimpleNamespace(
            metadata=metadata("pod", "pod-uid", owner("ReplicaSet", "rs", "rs-uid")),
            status=SimpleNamespace(phase="Running"),
        )
        self.replica_set = SimpleNamespace(
            metadata=metadata("rs", "rs-uid", owner("Deployment", "load", "deployment-uid")),
        )
        self.deployment = SimpleNamespace(
            metadata=metadata("load", "deployment-uid"),
            spec=SimpleNamespace(replicas=1),
        )
        self.core = Mock()
        self.apps = Mock()
        self.core.read_namespaced_pod.return_value = self.pod
        self.apps.read_namespaced_replica_set.return_value = self.replica_set
        self.apps.read_namespaced_deployment.return_value = self.deployment
        self.cleanup = DeploymentCleanup(self.core, self.apps, "run-1", 4000, workers=1)

    def test_running_pod_deletes_owning_deployment_with_preconditions(self):
        self.cleanup.delete_for_pod("test-ns", "pod", "pod-uid")
        args, kwargs = self.apps.delete_namespaced_deployment.call_args
        self.assertEqual(args, ("load", "test-ns"))
        options = kwargs["body"]
        self.assertEqual(options.propagation_policy, "Background")
        self.assertEqual(options.preconditions.uid, "deployment-uid")
        self.assertEqual(options.preconditions.resource_version, "123")

    def test_unsafe_or_changed_workloads_are_not_deleted(self):
        changes = (
            (self.pod.status, "phase", "Pending"),
            (self.pod.metadata, "uid", "replacement-pod"),
            (self.pod.metadata, "deletion_timestamp", "now"),
            (self.pod.metadata, "labels", {"group": "load", "telescope-run": "other-run"}),
            (self.replica_set.metadata, "uid", "replacement-rs"),
            (self.replica_set.metadata, "labels", {}),
            (self.deployment.metadata, "uid", "replacement-deployment"),
            (self.deployment.metadata, "labels", {}),
            (self.deployment.spec, "replicas", 2),
        )
        for obj, field, value in changes:
            with self.subTest(field=field, value=value), patch.object(obj, field, value):
                self.cleanup.delete_for_pod("test-ns", "pod", "pod-uid")
                self.apps.delete_namespaced_deployment.assert_not_called()

    def test_queue_is_bounded_and_deduplicated(self):
        self.cleanup.queue = queue.Queue(maxsize=1)
        self.cleanup.enqueue(self.pod)
        self.cleanup.enqueue(self.pod)
        self.assertEqual(self.cleanup.queue.qsize(), 1)
        self.pod.metadata.uid = "second-pod"
        self.cleanup.enqueue(self.pod)
        self.assertEqual(self.cleanup.queue.qsize(), 1)
        self.assertEqual(self.cleanup.counts["queue_full"], 1)
        self.assertNotIn(("test-ns", "pod", "second-pod"), self.cleanup.pending)

    def test_retry_uses_the_same_delete_limiter(self):
        limiter = Mock()
        limiter.wait.return_value = True
        self.cleanup.limiter = limiter
        attempts = []

        def delete(*_args, **_kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise ApiException(status=500, reason="etcd overloaded")
            self.cleanup.stop.set()

        self.apps.delete_namespaced_deployment.side_effect = delete
        self.cleanup.enqueue(self.pod)
        with self.assertLogs("cleanup_running_deployments", level="WARNING"):
            self.cleanup.worker()
        self.assertEqual(limiter.wait.call_count, 2)
        self.assertEqual(self.cleanup.counts["delete_accepted"], 1)
        self.assertFalse(self.cleanup.pending)

    def test_delete_limiter_paces_attempts_without_accumulated_burst(self):
        clock = [0.0]
        stop = Mock()

        def wait(delay):
            clock[0] += delay
            return False

        stop.wait.side_effect = wait
        limiter = DeleteLimiter(10, stop)
        with patch("cleanup_running_deployments.time.monotonic", side_effect=lambda: clock[0]):
            self.assertTrue(limiter.wait())
            self.assertTrue(limiter.wait())
            self.assertTrue(limiter.wait())
            self.assertAlmostEqual(clock[0], 0.2)
            clock[0] = 100
            self.assertTrue(limiter.wait())
            self.assertTrue(limiter.wait())
            self.assertAlmostEqual(clock[0], 100.1)

    def test_forbidden_stops_controller_with_explicit_failure(self):
        self.core.read_namespaced_pod.side_effect = ApiException(status=403, reason="forbidden")
        self.cleanup.enqueue(self.pod)
        with self.assertLogs("cleanup_running_deployments", level="WARNING"):
            self.cleanup.worker()
        self.assertTrue(self.cleanup.failed.is_set())
        self.apps.delete_namespaced_deployment.assert_not_called()

    def test_paginated_relist_recovers_running_pods(self):
        self.core.list_pod_for_all_namespaces.side_effect = [
            SimpleNamespace(
                metadata=SimpleNamespace(resource_version="200", _continue="page-2"),
                items=[],
            ),
            SimpleNamespace(
                metadata=SimpleNamespace(resource_version="200", _continue=""),
                items=[self.pod],
            ),
        ]
        self.assertEqual(self.cleanup.list_running_pods(), "200")
        self.assertEqual(self.cleanup.queue.qsize(), 1)
        self.assertEqual(
            self.core.list_pod_for_all_namespaces.call_args.kwargs["_continue"],
            "page-2",
        )


if __name__ == "__main__":
    unittest.main()
