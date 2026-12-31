import os
import shutil
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import cleanup as c
import audit


SUB = str(UUID(int=1))
OTHER = str(UUID(int=9))


def arm(number):
    run = str(UUID(int=number))
    primary = "sku-probe-" + run
    managed = primary + "-nodes"
    cluster = "probe-" + UUID(run).hex[:16]
    primary_id = f"/subscriptions/{SUB}/resourcegroups/{primary}"
    managed_id = f"/subscriptions/{SUB}/resourcegroups/{managed}"
    cluster_id = primary_id + "/providers/microsoft.containerservice/managedclusters/" + cluster
    pool_id = cluster_id + "/agentpools/system"
    vmss_id = managed_id + "/providers/microsoft.compute/virtualmachinescalesets/vmss"
    return c.Arm(run, primary, managed, cluster, primary_id, managed_id, cluster_id,
                 frozenset((cluster_id, pool_id)), frozenset((vmss_id,)))


class FakeClock:
    def __init__(self):
        self.value = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.value

    def utcnow(self):
        return datetime(2030, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=self.value)

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.value += seconds


class FakeJournal:
    def __init__(self):
        self.intents = set()

    def claimed(self, sub, primary_id):
        return (sub, primary_id) in self.intents

    def claim(self, sub, primary_id):
        key = (sub, primary_id)
        if key in self.intents:
            return False
        self.intents.add(key)
        return True


class FakeBackend:
    def __init__(self, scope):
        self.scope = scope
        self.groups = {}
        self.inventories = {}
        self.clusters = {}
        self.pool_lists = {}
        self.calls = []
        self.delete_error = None
        self.delete_removes = True
        self.overrides = {}
        for a in scope.arms:
            self.groups[a.primary] = c.Group(a.primary_id, a.run, "Succeeded")
            self.groups[a.managed] = c.Group(a.managed_id, a.run, "Succeeded")
            self.inventories[a.primary] = tuple(c.Resource(i, a.run, "Succeeded")
                                                 for i in a.primary_resources)
            self.inventories[a.managed] = tuple(c.Resource(i, a.run, "Succeeded")
                                                 for i in a.managed_resources)
            self.clusters[a.run] = c.ClusterRead(
                SUB, a.cluster_id, c.Cluster(a.cluster_id, a.run, "Succeeded", a.managed_id))
            self.pool_lists[a.run] = c.Pools(
                a.cluster_id, True,
                tuple(r for r in self.inventories[a.primary] if "/agentpools/" in r.id))

    def exists(self, sub, name):
        self.calls.append(("exists", sub, name))
        value = c.Exists(sub, name, name in self.groups)
        return self.overrides.get(("exists", name), value)

    def show(self, sub, name):
        self.calls.append(("show", sub, name))
        value = (c.Show(sub, name, self.groups[name]) if name in self.groups else
                 c.Show(sub, name, error="ResourceGroupNotFound", error_group=name))
        return self.overrides.get(("show", name), value)

    def inventory(self, sub, name):
        self.calls.append(("inventory", sub, name))
        value = c.Inventory(sub, name, True, self.inventories[name])
        return self.overrides.get(("inventory", name), value)

    def cluster(self, sub, a):
        self.calls.append(("cluster", sub, a.cluster_id))
        return self.overrides.get(("cluster", a.run), self.clusters[a.run])

    def pools(self, sub, a):
        self.calls.append(("pools", sub, a.cluster_id))
        return self.overrides.get(("pools", a.run), self.pool_lists[a.run])

    def operations(self, sub, resource_id):
        self.calls.append(("operations", sub, resource_id))
        return self.overrides.get(("operations", resource_id),
                                  c.Operations(resource_id, True, ("Succeeded",)))

    def delete_primary(self, sub, name):
        self.calls.append(("delete", sub, name))
        if self.delete_error:
            raise self.delete_error
        if self.delete_removes:
            a = next(a for a in self.scope.arms if a.primary == name)
            self.groups.pop(a.primary, None)
            self.groups.pop(a.managed, None)


@unittest.skipUnless(os.name == "posix", "private POSIX directory primitives required")
class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.directory = ROOT / "tests" / (".cleanup-test-" + uuid4().hex)
        self.directory.mkdir(mode=0o700)
        self.names = ("kubeconfig", "key", "key.pub")
        for name in self.names:
            (self.directory / name).write_text("private", encoding="utf-8")
        self.a = arm(2)
        self.scope = c.Scope(SUB, (self.a,))
        self.backend = FakeBackend(self.scope)
        self.journal = FakeJournal()
        self.clock = FakeClock()
        self.auth = c.Authorization(SUB, frozenset((self.a.primary_id,)), "delete-primary-groups")

    def tearDown(self):
        shutil.rmtree(self.directory)

    def execute(self, *, auth="default", max_wait=60):
        return c.simulate_cleanup(self.scope, self.backend, self.journal, self.clock,
                                  self.auth if auth == "default" else auth,
                                  self.directory, self.names, max_wait=max_wait)

    def deletes(self):
        return [call for call in self.backend.calls if call[0] == "delete"]

    def assert_blocked_before_delete(self):
        result = self.execute()
        self.assertEqual(result.status, "blocked", result)
        self.assertEqual(self.deletes(), [])
        self.assertTrue(all(not (self.directory / name).exists() for name in self.names))

    def test_scoped_cleanup_and_independent_two_round_absence(self):
        result = self.execute()
        self.assertEqual(result.status, "simulated-groups-absent")
        self.assertEqual(self.deletes(), [("delete", SUB, self.a.primary)])
        self.assertEqual(self.clock.sleeps, [15])
        self.assertEqual(len(result.observations), 4)
        for group in (self.a.primary, self.a.managed):
            rows = [row for row in result.observations if row.group == group]
            self.assertEqual(len(rows), 2)
            self.assertGreaterEqual(rows[1].monotonic - rows[0].monotonic, 15)
            self.assertTrue(all(row.exists.value is False and
                                row.show.error == "ResourceGroupNotFound" and
                                row.show.error_group == group for row in rows))
        self.assertTrue(all(not (self.directory / name).exists() for name in self.names))
        self.assertNotEqual(result.status, "audit-ready")
        rows = c.simulated_audit_rows(result)
        self.assertEqual(audit.check_absence(SUB, [self.a.primary, self.a.managed], rows),
                         {"kind": "offline-audit-structure-unverified", "groups": 2})

    def test_requires_exact_explicit_authorization(self):
        for bad in (None, replace(self.auth, subscription=OTHER),
                    replace(self.auth, action="delete-managed-groups"),
                    replace(self.auth, primary_ids=frozenset((self.a.managed_id,)))):
            with self.subTest(bad=bad):
                result = self.execute(auth=bad)
                self.assertEqual(result.status, "blocked")
                self.assertFalse(self.deletes())

    def test_wrong_group_tag_id_or_state_blocks(self):
        for bad in (c.Group(self.a.primary_id, str(UUID(int=999)), "Succeeded"),
                    c.Group(self.a.managed_id, self.a.run, "Succeeded"),
                    c.Group(self.a.primary_id, self.a.run, "Deleting")):
            with self.subTest(bad=bad):
                self.backend.overrides[("show", self.a.primary)] = c.Show(SUB, self.a.primary, bad)
                self.assert_blocked_before_delete()

    def test_cluster_link_and_terminal_state_and_identity(self):
        good = self.backend.clusters[self.a.run].value
        for bad in (replace(good, managed_id=self.a.primary_id),
                    replace(good, state="Updating"), replace(good, id=self.a.managed_id),
                    replace(good, run_tag="foreign")):
            with self.subTest(bad=bad):
                self.backend.overrides[("cluster", self.a.run)] = c.ClusterRead(SUB, self.a.cluster_id, bad)
                self.assert_blocked_before_delete()

    def test_foreign_duplicate_incomplete_inventory_or_unknown_operations_block(self):
        original = self.backend.inventories[self.a.managed]
        foreign = c.Resource(self.a.managed_id + "/providers/foreign/type/name", self.a.run, "Succeeded")
        for inventory in (c.Inventory(SUB, self.a.managed, False, original),
                          c.Inventory(OTHER, self.a.managed, True, original),
                          c.Inventory(SUB, self.a.managed, True, original + (foreign,)),
                          c.Inventory(SUB, self.a.managed, True, original + original),
                          c.Inventory(SUB, self.a.managed, True, (replace(original[0], run_tag="x"),))):
            with self.subTest(inventory=inventory):
                self.backend.overrides[("inventory", self.a.managed)] = inventory
                self.assert_blocked_before_delete()
        self.backend.overrides.clear()
        for operations in (c.Operations(self.a.primary_id, False, ()),
                           c.Operations(self.a.primary_id, True, ("InProgress",)),
                           c.Operations(self.a.primary_id, True, ("Unknown",)),
                           c.Operations(self.a.managed_id, True, ())):
            with self.subTest(operations=operations):
                self.backend.overrides[("operations", self.a.primary_id)] = operations
                self.assert_blocked_before_delete()

    def test_pool_must_be_complete_owned_terminal_and_match_inventory(self):
        pools = self.backend.pool_lists[self.a.run]
        for bad in (replace(pools, complete=False),
                    replace(pools, cluster_id=self.a.managed_id),
                    replace(pools, pools=()),
                    replace(pools, pools=(replace(pools.pools[0], state="Updating"),)),
                    replace(pools, pools=(replace(pools.pools[0], run_tag="foreign"),))):
            with self.subTest(bad=bad):
                self.backend.overrides[("pools", self.a.run)] = bad
                self.assert_blocked_before_delete()

    def test_partial_primary_only_requires_explicit_cluster_not_found(self):
        self.backend.groups.pop(self.a.managed)
        self.backend.inventories[self.a.primary] = ()
        self.backend.clusters[self.a.run] = c.ClusterRead(
            SUB, self.a.cluster_id, error="ResourceNotFound", error_id=self.a.cluster_id)
        self.assertEqual(self.execute().status, "simulated-groups-absent")
        self.assertEqual(len(self.deletes()), 1)

    def test_ambiguous_cluster_absence_or_lingering_managed_group_blocks(self):
        self.backend.inventories[self.a.primary] = ()
        self.backend.clusters[self.a.run] = c.ClusterRead(SUB, self.a.cluster_id)
        self.assert_blocked_before_delete()
        self.backend.groups.pop(self.a.primary)
        self.assert_blocked_before_delete()

    def test_read_errors_and_mixed_results_are_not_absence(self):
        self.backend.groups.clear()
        for show in (c.Show(SUB, self.a.primary, error="Forbidden", error_group=self.a.primary),
                     c.Show(SUB, self.a.primary, error="ResourceGroupNotFound", error_group="other"),
                     c.Show(OTHER, self.a.primary, error="ResourceGroupNotFound", error_group=self.a.primary),
                     c.Show(SUB, self.a.primary)):
            with self.subTest(show=show):
                self.backend.overrides[("show", self.a.primary)] = show
                self.assert_blocked_before_delete()
        self.backend.overrides.clear()
        self.backend.overrides[("exists", self.a.primary)] = c.Exists(SUB, self.a.primary, 0)
        self.assert_blocked_before_delete()

    def test_uncertain_delete_never_resubmitted_even_on_new_invocation(self):
        self.backend.delete_error = TimeoutError("unknown outcome")
        first = self.execute()
        self.assertEqual(first.status, "audit-pending")
        self.assertEqual(len(self.deletes()), 1)
        self.backend.delete_error = None
        self.assertEqual(self.execute().status, "audit-pending")
        self.assertEqual(len(self.deletes()), 1)
        self.backend.groups.clear()
        self.assertEqual(self.execute().status, "simulated-groups-absent")
        self.assertEqual(len(self.deletes()), 1)

    def test_accepted_delete_is_not_success_and_never_resubmitted(self):
        self.backend.delete_removes = False
        self.assertEqual(self.execute(max_wait=15).status, "audit-pending")
        self.assertEqual(self.clock.sleeps, [10])
        self.assertEqual(self.execute().status, "audit-pending")
        self.assertEqual(len(self.deletes()), 1)

    def test_every_arm_is_checked_before_first_delete(self):
        second = arm(3)
        self.scope = c.Scope(SUB, (self.a, second))
        self.backend = FakeBackend(self.scope)
        self.auth = c.Authorization(SUB, frozenset(a.primary_id for a in self.scope.arms),
                                    "delete-primary-groups")
        self.backend.groups[second.managed] = c.Group(second.managed_id, "foreign", "Succeeded")
        self.assert_blocked_before_delete()
        self.backend.groups[second.managed] = c.Group(second.managed_id, second.run, "Succeeded")
        result = self.execute()
        self.assertEqual(result.status, "simulated-groups-absent")
        self.assertEqual(len(result.observations), 8)
        self.assertEqual({row.group for row in result.observations},
                         {self.a.primary, self.a.managed, second.primary, second.managed})
        self.assertEqual({call[2] for call in self.deletes()}, {self.a.primary, second.primary})

    def test_predelete_readback_is_repeated_and_drift_stops_submission(self):
        original = self.backend.inventory
        count = 0

        def drifting(sub, name):
            nonlocal count
            result = original(sub, name)
            if name == self.a.primary:
                count += 1
                if count == 2:
                    return replace(result, complete=False)
            return result
        self.backend.inventory = drifting
        self.assert_blocked_before_delete()

    def test_drift_after_intent_never_submits_or_retries(self):
        original = self.backend.inventory
        count = 0

        def drifting(sub, name):
            nonlocal count
            result = original(sub, name)
            if name == self.a.primary:
                count += 1
                if count == 3:
                    return replace(result, complete=False)
            return result
        self.backend.inventory = drifting
        self.assertEqual(self.execute().status, "audit-pending")
        self.assertTrue(self.journal.claimed(SUB, self.a.primary_id))
        self.assertFalse(self.deletes())
        self.assertEqual(self.execute().status, "audit-pending")
        self.assertFalse(self.deletes())

    def test_timeout_and_access_denied_reads_are_not_treated_as_not_found(self):
        for error in (TimeoutError(), PermissionError()):
            with self.subTest(error=error):
                def fail(sub, name):
                    raise error
                self.backend.show = fail
                self.assert_blocked_before_delete()

    def test_failure_after_submission_does_not_claim_absence(self):
        original = self.backend.delete_primary

        def submitted_then_forbidden(sub, name):
            original(sub, name)
            self.backend.overrides[("show", name)] = c.Show(
                sub, name, error="Forbidden", error_group=name)
        self.backend.delete_primary = submitted_then_forbidden
        result = self.execute()
        self.assertEqual(result.status, "audit-pending")
        self.assertFalse(result.observations)
        self.assertEqual(len(self.deletes()), 1)

    def test_invalid_operation_on_expected_but_absent_resource_blocks(self):
        self.backend.groups.pop(self.a.managed)
        self.backend.inventories[self.a.primary] = ()
        self.backend.clusters[self.a.run] = c.ClusterRead(
            SUB, self.a.cluster_id, error="ResourceNotFound", error_id=self.a.cluster_id)
        self.backend.overrides[("operations", self.a.cluster_id)] = c.Operations(
            self.a.cluster_id, True, ("InProgress",))
        self.assert_blocked_before_delete()

    def test_short_sleep_or_clock_regression_cannot_prove_absence(self):
        self.backend.groups.clear()
        self.clock.sleep = lambda seconds: None
        result = self.execute()
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.observations, ())

    def test_wall_clock_uncertainty_blocks_even_when_monotonic_passes(self):
        self.backend.groups.clear()
        self.clock.utcnow = lambda: datetime(2030, 1, 1, tzinfo=timezone.utc)
        result = self.execute()
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.observations, ())

    def test_ambiguous_intent_persistence_stops_without_submitting(self):
        def claim_then_fail(sub, primary_id):
            self.journal.intents.add((sub, primary_id))
            raise TimeoutError("uncertain journal write")
        self.journal.claim = claim_then_fail
        self.assertEqual(self.execute().status, "audit-pending")
        self.assertFalse(self.deletes())
        self.assertEqual(self.execute().status, "audit-pending")
        self.assertFalse(self.deletes())

    def test_credentials_fail_closed_for_symlink_hardlink_and_public_directory(self):
        (self.directory / "key").unlink()
        (self.directory / "key").symlink_to(self.directory / "kubeconfig")
        self.assertEqual(self.execute().status, "blocked")
        self.assertTrue((self.directory / "key").is_symlink())
        self.assertTrue((self.directory / "kubeconfig").exists())
        (self.directory / "key").unlink()
        (self.directory / "key").write_text("private", encoding="utf-8")
        os.link(self.directory / "key", self.directory / "hardlink")
        with self.assertRaises(c.Blocked):
            c.clear_credentials(self.directory, ("key",))
        os.chmod(self.directory, 0o755)
        with self.assertRaises(c.Blocked):
            c.clear_credentials(self.directory, ("key",))

    def test_invalid_credential_names_do_not_escape_directory(self):
        with self.assertRaises(c.Blocked):
            c.clear_credentials(self.directory, ("../key",))
        self.assertTrue((self.directory / "key").exists())

    def test_scope_validation_rejects_mismatched_names_ids_and_duplicates(self):
        for bad in (replace(self.a, primary="arbitrary"),
                    replace(self.a, managed_id=self.a.primary_id),
                    replace(self.a, cluster_id=self.a.managed_id),
                    replace(self.a, run="not-a-uuid"),
                    replace(self.a, managed_resources=frozenset((self.a.cluster_id,))),
                    replace(self.a, primary_resources=frozenset())):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                c.Scope(SUB, (bad,))
        with self.assertRaises(ValueError):
            c.Scope(SUB, (self.a, self.a))
        with self.assertRaises(ValueError):
            c.Scope(OTHER, (self.a,))


if __name__ == "__main__":
    unittest.main()
