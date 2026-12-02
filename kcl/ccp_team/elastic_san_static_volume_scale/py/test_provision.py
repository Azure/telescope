import asyncio
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from azure.core.credentials import AccessToken
from azure.core.pipeline.transport import AsyncHttpTransport

# azure-core has no public response class that can be built without a real
# HTTP library.
from azure.core.rest._http_response_impl_async import AsyncHttpResponseImpl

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
            {"name": "a", "vnetSubnetID": "/subnets/nodes"},
            {"name": "b", "vnetSubnetID": "/subnets/nodes"},
            {"name": "c"},
        ],
    },
}
# sha256("abc") starts with ba7816bf, which the SAN names embed.
SAN_ID = (
    "/subscriptions/sub-1/resourceGroups/MC_rg"
    "/providers/Microsoft.ElasticSan/elasticSans/tel-esan-ba7816bf-00"
)
# The SDK spells "volumegroups" in lower case in its request paths.
GROUP_ID = f"{SAN_ID}/volumegroups/vg-000"


class CountingLimiter:
    """Stands in for pyrate_limiter.Limiter: admits at once, counts the slots."""

    def __init__(self):
        self.slots = 0

    async def try_acquire_async(self):
        self.slots += 1


class FakeCredential:
    async def get_token(self, *_, **__):
        return AccessToken("token", int(time.time()) + 3_600)


class FakeResponse(AsyncHttpResponseImpl):
    def __init__(self, request, status, body):
        super().__init__(
            request=request,
            internal_response=None,
            status_code=status,
            reason="",
            content_type="application/json",
            headers={},
            stream_download_generator=None,
        )
        self._content = json.dumps(body).encode()

    async def close(self):
        pass


class FakeArm(AsyncHttpTransport):
    """Azure Resource Manager in memory, as the transport of the SDK clients.

    Only the HTTP round trip is replaced, so the SDK's retries, paging and
    models and provision's RateLimitPolicy run for real. A PUT stores the
    resource as Succeeded unless its path is in `fail_once` (that one PUT
    stores it as Failed) or `fail_always`. A path in `throttle_once` gets one
    429 first. A List returns `page_size` resources per page.
    """

    def __init__(self):
        self.resources = {}
        self.fail_once = set()
        self.fail_always = set()
        self.throttle_once = set()
        self.page_size = 1_000
        self.calls = []

    async def open(self):
        pass

    async def close(self):
        pass

    async def __aexit__(self, *_):
        pass

    async def send(self, request, **_):
        url = urlsplit(request.url)
        self.calls.append((request.method, url.path))
        if url.path in self.throttle_once:
            self.throttle_once.remove(url.path)
            return FakeResponse(request, 429, {})
        return FakeResponse(request, *self.respond(request, url))

    def respond(self, request, url):
        """The status and JSON body of the response."""
        if request.method == "PUT":
            payload = json.loads(request.content)
            state = "Succeeded"
            if url.path in self.fail_always:
                state = "Failed"
            if url.path in self.fail_once:
                self.fail_once.remove(url.path)
                state = "Failed"
            properties = {**payload["properties"], "provisioningState": state}
            if "/volumes/" in url.path:
                properties["storageTarget"] = {
                    "targetIqn": f"iqn.fake:{url.path.rsplit('/', 1)[1]}",
                    "targetPortalHostname": "fake.portal",
                    "targetPortalPort": 3260,
                }
            self.resources[url.path] = {
                **payload,
                "id": url.path,
                "name": url.path.rsplit("/", 1)[1],
                "properties": properties,
            }
            return 201, self.resources[url.path]
        if request.method == "DELETE":
            del self.resources[url.path]
            return 200, {}
        if url.path.endswith("/volumes"):
            children = [
                resource
                for child_path, resource in self.resources.items()
                if child_path.startswith(url.path + "/")
            ]
            skip = int(parse_qs(url.query).get("skip", ["0"])[0])
            page = {"value": children[skip : skip + self.page_size]}
            if skip + self.page_size < len(children):
                page["nextLink"] = (
                    f"https://management.azure.com{url.path}"
                    f"?skip={skip + self.page_size}"
                )
            return 200, page
        if url.path not in self.resources:
            return 404, {}
        return 200, self.resources[url.path]

    def count(self, method, fragment):
        return sum(
            called == method and fragment in path for called, path in self.calls
        )


class ProvisionTest(unittest.TestCase):
    def setUp(self):
        self.arm = FakeArm()
        self.arm.resources[CLUSTER_ID] = CLUSTER
        self.rate_limit_policy = provision.RateLimitPolicy(
            CountingLimiter(), CountingLimiter()
        )
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.volumes_file = Path(directory.name) / "volumes.tsv"

    def provision(self, volume_total, volume_target_total):
        """`volume_total` is what kubectl prints for the ConfigMap's volumeTotal."""
        arguments = provision.parse_arguments(
            [
                f"--cluster-id={CLUSTER_ID}",
                f"--volume-target-total={volume_target_total}",
                f"--volumes-file={self.volumes_file}",
            ]
        )
        kubectl = subprocess.CompletedProcess([], 0, stdout=str(volume_total))
        with mock.patch("subprocess.run", return_value=kubectl):
            asyncio.run(
                provision.provision(
                    arguments,
                    FakeCredential(),
                    self.rate_limit_policy,
                    transport=self.arm,
                )
            )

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
            [SAN_ID, GROUP_ID, f"{SAN_ID}/volumegroups/vg-001"],
        )
        san = self.arm.resources[SAN_ID]
        self.assertEqual(san["location"], "eastus2")
        self.assertEqual(san["tags"]["telescopeClusterUid"], "abc")
        self.assertEqual(san["properties"]["baseSizeTiB"], 3)
        self.assertEqual(san["properties"]["extendedCapacitySizeTiB"], 17)
        self.assertEqual(
            self.arm.resources[GROUP_ID]["properties"]["networkAcls"],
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

    def test_cluster_without_the_configmap_starts_at_index_zero(self):
        # kubectl --ignore-not-found prints nothing for a missing ConfigMap.
        self.provision("", 100)

        lines = self.volume_lines()
        self.assertEqual(len(lines), 100)
        self.assertEqual(lines[0].split("\t")[0], "0")

    def test_growing_adds_only_the_new_range(self):
        self.provision(0, 150)
        self.arm.calls.clear()

        self.provision(150, 250)

        self.assertEqual(self.arm.count("PUT", "/volumes/"), 100)
        self.assertEqual(self.arm.count("PUT", "/volumegroups/vg-001"), 50)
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
                f"{SAN_ID}/volumegroups/vg-199",
                next_san_id,
                f"{next_san_id}/volumegroups/vg-000",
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
        failed = f"{GROUP_ID}/volumes/vol-0007"
        self.arm.fail_once.add(failed)

        self.provision(0, 100)

        self.assertEqual(self.arm.count("DELETE", "/volumes/"), 1)
        self.assertEqual(self.arm.count("PUT", "/volumes/"), 101)
        self.assertEqual(
            self.arm.resources[failed]["properties"]["provisioningState"], "Succeeded"
        )

    def test_volume_that_never_succeeds_fails_the_run(self):
        self.arm.fail_always.add(f"{GROUP_ID}/volumes/vol-0007")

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
                "agentPoolProfiles": [{"name": "a"}],
            },
        }

        with self.assertRaisesRegex(ValueError, "AKS-managed virtual network"):
            self.provision(0, 100)

        self.assertEqual(self.arm.calls, [("GET", CLUSTER_ID)])

    def test_writes_take_write_slots_and_lists_take_list_slots(self):
        self.provision(0, 100)

        # The SAN, the volume group and the volumes; none for the GETs.
        self.assertEqual(self.rate_limit_policy.write_limiter.slots, 1 + 1 + 100)
        self.assertEqual(
            self.rate_limit_policy.list_limiter.slots,
            self.arm.count("GET", f"{GROUP_ID}/volumes"),
        )

    def test_retry_of_a_throttled_write_takes_another_write_slot(self):
        self.arm.throttle_once.add(f"{GROUP_ID}/volumes/vol-0007")

        self.provision(0, 100)

        self.assertEqual(self.arm.count("PUT", "/volumes/"), 101)
        self.assertEqual(self.rate_limit_policy.write_limiter.slots, 1 + 1 + 101)

    def test_retry_of_a_throttled_list_takes_another_list_slot(self):
        self.arm.throttle_once.add(f"{GROUP_ID}/volumes")

        self.provision(0, 100)

        # Before the writes, the throttled attempt, and after the writes.
        self.assertEqual(self.rate_limit_policy.list_limiter.slots, 3)

    def test_every_page_of_a_list_takes_a_list_slot(self):
        self.arm.page_size = 60

        self.provision(0, 100)

        # One page before the writes, when the group is empty, and two after.
        self.assertEqual(self.rate_limit_policy.list_limiter.slots, 3)
        self.assertEqual(len(self.volume_lines()), 100)

    def test_target_already_reached_writes_an_empty_volumes_file(self):
        self.provision(150, 150)

        self.assertEqual(self.arm.calls, [("GET", CLUSTER_ID)])
        self.assertEqual(self.volumes_file.read_text(), "")


if __name__ == "__main__":
    unittest.main()
