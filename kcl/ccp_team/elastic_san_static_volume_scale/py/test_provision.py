import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import arm_client
import provision


CLUSTER_ID = (
    "/subscriptions/sub-1/resourceGroups/rg"
    "/providers/Microsoft.ContainerService/managedClusters/aks"
)
CLUSTER = {
    "location": "eastus2",
    "properties": {
        "resourceUID": "abc",
        "nodeResourceGroup": "MC_rg",
        # Two pools share a subnet; one is on an AKS-managed network.
        "agentPoolProfiles": [
            {"vnetSubnetID": "/subnets/nodes"},
            {"vnetSubnetID": "/subnets/nodes"},
            {},
        ],
    },
}
# sha256("abc") starts with ba7816bf, which the SAN names embed.
SAN_ID = (
    "/subscriptions/sub-1/resourceGroups/MC_rg"
    "/providers/Microsoft.ElasticSan/elasticSans/tel-esan-ba7816bf-00"
)


class FakeClock:
    """Clock whose `sleep` advances time at once and records the request."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeArmClient(arm_client.ArmClient):
    """ArmClient whose HTTP round trip is served from a dict of resources.

    Only `_send_request_once` and the HTTP session are replaced, so rate
    limiting, retries and paging run for real; the limiters keep the production
    windows but wait on a FakeClock. A PUT stores the resource as Succeeded
    unless its ID is in `fail_once` (that one PUT stores it as Failed) or
    `fail_always`. Statuses queued in `statuses` are returned first, one per
    call, with no body.
    """

    def __init__(self):
        self.clock = FakeClock()
        super().__init__(
            arm_client.RateLimiter(
                arm_client.WRITE_WINDOWS, self.clock, self.clock.sleep
            ),
            arm_client.RateLimiter(
                arm_client.LIST_WINDOWS, self.clock, self.clock.sleep
            ),
        )
        self.resources = {}
        self.fail_once = set()
        self.fail_always = set()
        self.statuses = []
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def _send_request_once(self, method, url, payload):
        resource_id = url.removeprefix(arm_client.ARM_ENDPOINT).split("?")[0]
        self.calls.append((method, resource_id))
        if self.statuses:
            status, headers = self.statuses.pop(0)
            return status, headers, ""
        if method == "PUT":
            state = "Succeeded"
            if resource_id in self.fail_always:
                state = "Failed"
            if resource_id in self.fail_once:
                self.fail_once.remove(resource_id)
                state = "Failed"
            properties = {**payload["properties"], "provisioningState": state}
            if "/volumes/" in resource_id:
                properties["storageTarget"] = {
                    "targetIqn": f"iqn.fake:{resource_id.rsplit('/', 1)[1]}",
                    "targetPortalHostname": "fake.portal",
                    "targetPortalPort": 3260,
                }
            self.resources[resource_id] = {
                **payload,
                "id": resource_id,
                "name": resource_id.rsplit("/", 1)[1],
                "properties": properties,
            }
            return 201, {}, json.dumps(self.resources[resource_id])
        if method == "DELETE":
            del self.resources[resource_id]
            return 200, {}, ""
        if resource_id.endswith("/volumes"):
            children = [
                resource
                for child_id, resource in self.resources.items()
                if child_id.startswith(resource_id + "/")
            ]
            return 200, {}, json.dumps({"value": children})
        if resource_id not in self.resources:
            return 404, {}, "not found"
        return 200, {}, json.dumps(self.resources[resource_id])

    def count(self, method, fragment):
        return sum(
            called == method and fragment in resource_id
            for called, resource_id in self.calls
        )


def acquire(limiter, times):
    async def run():
        for _ in range(times):
            await limiter.acquire()

    asyncio.run(run())


class RateLimiterTest(unittest.TestCase):
    def test_calls_within_the_limit_do_not_wait(self):
        clock = FakeClock()
        acquire(arm_client.RateLimiter(((20, 1.1),), clock, clock.sleep), 20)
        self.assertEqual(clock.sleeps, [])

    def test_call_over_the_limit_waits_for_the_window_to_pass(self):
        clock = FakeClock()
        acquire(arm_client.RateLimiter(((20, 1.1),), clock, clock.sleep), 21)
        self.assertEqual(clock.sleeps, [1.1])

    def test_slowest_window_decides_the_wait(self):
        clock = FakeClock()
        acquire(arm_client.RateLimiter(((2, 100.0), (1, 1.0)), clock, clock.sleep), 3)
        # Second call waits out the 1-per-second window, the third then has to
        # wait for the first call to leave the 2-per-100-seconds window.
        self.assertEqual(clock.sleeps, [1.0, 99.0])


class RequestTest(unittest.TestCase):
    def setUp(self):
        self.client = FakeArmClient()
        self.slept = []

        async def record_sleep(seconds):
            self.slept.append(seconds)

        patcher = mock.patch.object(arm_client.asyncio, "sleep", record_sleep)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_throttled_write_honors_retry_after_and_is_rate_limited_again(self):
        self.client.statuses = [(429, {"retry-after": "7"})]
        result = asyncio.run(
            self.client.request("PUT", "/sans/a", {"properties": {"sizeGiB": 1}})
        )
        self.assertEqual(result["properties"]["provisioningState"], "Succeeded")
        self.assertEqual(self.slept, [7.0])
        self.assertEqual(len(self.client.write_limiter.admitted[0]), 2)

    def test_retry_after_milliseconds_header(self):
        self.client.statuses = [(503, {"x-ms-retry-after-ms": "250"})]
        self.client.resources["/sans/a"] = {"name": "a"}
        asyncio.run(self.client.request("GET", "/sans/a"))
        self.assertEqual(self.slept, [0.25])

    def test_not_found_is_raised_without_retrying(self):
        with self.assertRaises(arm_client.ArmError) as raised:
            asyncio.run(self.client.request("GET", "/sans/missing"))
        self.assertEqual(raised.exception.status, 404)
        self.assertEqual(self.client.calls, [("GET", "/sans/missing")])

    def test_write_gives_up_after_eight_attempts(self):
        self.client.statuses = [(429, {"retry-after": "1"})] * 8
        with self.assertRaises(arm_client.ArmError) as raised:
            asyncio.run(self.client.request("DELETE", "/sans/a"))
        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(len(self.client.calls), 8)

    def test_reads_do_not_use_the_write_limiter(self):
        self.client.resources["/sans/a"] = {"name": "a"}
        asyncio.run(self.client.request("GET", "/sans/a"))
        self.assertEqual(len(self.client.write_limiter.admitted[0]), 0)

    def test_list_takes_one_list_slot_per_page(self):
        self.client.resources["/sans/a/volumes/v0"] = {"name": "v0"}
        items = asyncio.run(self.client.list_all("/sans/a/volumes"))
        self.assertEqual(items, [{"name": "v0"}])
        self.assertEqual(len(self.client.list_limiter.admitted[0]), 1)

    def test_throttled_list_is_rate_limited_again(self):
        self.client.statuses = [(429, {"retry-after": "7"})]
        asyncio.run(self.client.list_all("/sans/a/volumes"))
        self.assertEqual(self.slept, [7.0])
        self.assertEqual(len(self.client.list_limiter.admitted[0]), 2)


class ProvisionTest(unittest.TestCase):
    def setUp(self):
        self.arm = FakeArmClient()
        self.arm.resources[CLUSTER_ID] = CLUSTER
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.volumes_file = Path(directory.name) / "volumes.tsv"

    def provision(self, volume_total, volume_target_total):
        arguments = provision.parse_arguments(
            [
                f"--cluster-id={CLUSTER_ID}",
                f"--volume-total={volume_total}",
                f"--volume-target-total={volume_target_total}",
                f"--volumes-file={self.volumes_file}",
            ]
        )
        asyncio.run(provision.provision(self.arm, arguments))

    def parents(self):
        return sorted(
            resource_id
            for resource_id in self.arm.resources
            if "/volumes/" not in resource_id and resource_id != CLUSTER_ID
        )

    def volume_lines(self):
        return self.volumes_file.read_text().splitlines()

    def test_fresh_cluster_creates_parents_and_volumes(self):
        self.provision(0, 150)

        self.assertEqual(self.arm.count("PUT", "/volumes/"), 150)
        self.assertEqual(self.arm.count("DELETE", "/volumes/"), 0)
        self.assertEqual(
            self.parents(),
            [SAN_ID, f"{SAN_ID}/volumeGroups/vg-000", f"{SAN_ID}/volumeGroups/vg-001"],
        )
        san = self.arm.resources[SAN_ID]
        self.assertEqual(san["location"], "eastus2")
        self.assertEqual(san["tags"]["telescopeClusterUid"], "abc")
        self.assertEqual(san["properties"]["baseSizeTiB"], 3)
        self.assertEqual(san["properties"]["extendedCapacitySizeTiB"], 17)
        self.assertEqual(
            self.arm.resources[f"{SAN_ID}/volumeGroups/vg-001"]["properties"][
                "networkAcls"
            ],
            {"virtualNetworkRules": [{"id": "/subnets/nodes", "action": "Allow"}]},
        )
        lines = self.volume_lines()
        self.assertEqual(len(lines), 150)
        self.assertEqual(
            lines[149],
            "149\ttelescope-esan-san-000-group-001\tsan-000-group-001-volume-0049"
            "\ttel-esan-ba7816bf-00"
            "\tmc_rg#tel-esan-ba7816bf-00#vg-001#vol-0049"
            "\tiqn.fake:vol-0049\tfake.portal:3260",
        )

    def test_growing_adds_only_the_new_range(self):
        self.provision(0, 150)
        self.arm.calls.clear()

        self.provision(150, 250)

        self.assertEqual(self.arm.count("PUT", "/volumes/"), 100)
        self.assertEqual(self.arm.count("PUT", "/volumeGroups/vg-001"), 50)
        # The cluster, one SAN, three volume groups, 250 volumes.
        self.assertEqual(len(self.arm.resources), 1 + 1 + 3 + 250)
        self.assertEqual(len(self.volume_lines()), 100)

    def test_range_crossing_a_san_boundary_starts_the_next_san(self):
        next_san_id = SAN_ID.removesuffix("-00") + "-01"

        # A SAN holds 200 x 100 = 20,000 volumes.
        self.provision(19_950, 20_050)

        self.assertEqual(
            self.parents(),
            [
                SAN_ID,
                f"{SAN_ID}/volumeGroups/vg-199",
                next_san_id,
                f"{next_san_id}/volumeGroups/vg-000",
            ],
        )
        self.assertEqual(
            self.volume_lines()[-1],
            "20049\ttelescope-esan-san-001-group-000\tsan-001-group-000-volume-0049"
            "\ttel-esan-ba7816bf-01"
            "\tmc_rg#tel-esan-ba7816bf-01#vg-000#vol-0049"
            "\tiqn.fake:vol-0049\tfake.portal:3260",
        )

    def test_rerun_after_a_failed_bind_keeps_volumes_that_already_exist(self):
        # A run whose bind step failed leaves the volumes in ARM and volumeTotal
        # unchanged, so the next run is given the same range again.
        self.provision(0, 150)
        self.volumes_file.unlink()
        self.arm.calls.clear()

        self.provision(0, 150)

        self.assertEqual(self.arm.count("PUT", ""), 0)
        self.assertEqual(self.arm.count("DELETE", ""), 0)
        self.assertEqual(len(self.volume_lines()), 150)

    def test_failed_volume_is_deleted_and_created_again(self):
        failed = f"{SAN_ID}/volumeGroups/vg-000/volumes/vol-0007"
        self.arm.fail_once.add(failed)

        self.provision(0, 100)

        self.assertEqual(self.arm.count("DELETE", "/volumes/"), 1)
        self.assertEqual(self.arm.count("PUT", "/volumes/"), 101)
        self.assertEqual(
            self.arm.resources[failed]["properties"]["provisioningState"], "Succeeded"
        )

    def test_volume_that_never_succeeds_fails_the_run(self):
        self.arm.fail_always.add(f"{SAN_ID}/volumeGroups/vg-000/volumes/vol-0007")

        with self.assertRaisesRegex(
            RuntimeError, "failed to repair 1 volumes after 5 rounds"
        ):
            self.provision(0, 100)

        # No volumes file, so the bind step has nothing to bind.
        self.assertFalse(self.volumes_file.exists())

    def test_target_below_volume_total_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "shrinking is not supported"):
            self.provision(150, 100)

        self.assertEqual(self.arm.calls, [])

    def test_cluster_on_a_managed_virtual_network_is_rejected(self):
        self.arm.resources[CLUSTER_ID] = {
            "location": "eastus2",
            "properties": {
                "resourceUID": "abc",
                "nodeResourceGroup": "MC_rg",
                "agentPoolProfiles": [{}],
            },
        }

        with self.assertRaisesRegex(ValueError, "AKS-managed virtual network"):
            self.provision(0, 100)

        self.assertEqual(self.arm.calls, [("GET", CLUSTER_ID)])

    def test_target_already_reached_writes_an_empty_volumes_file(self):
        self.provision(150, 150)

        self.assertEqual(self.arm.calls, [("GET", CLUSTER_ID)])
        self.assertEqual(self.volumes_file.read_text(), "")


if __name__ == "__main__":
    unittest.main()
