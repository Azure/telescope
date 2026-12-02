#!/usr/bin/env python3
"""Create the Elastic SAN volumes of one AKS cluster.

For the volume indexes [0, --volume-total) this creates the SANs and volume
groups that do not exist yet in the cluster's node resource group, open to the
cluster's node subnets, drives every volume to Succeeded (deleting and
recreating the ones ARM failed), and writes one line per volume to
--volumes-file for the pipeline's bind step. Volumes that already exist and are
Succeeded are left alone, so a failed run can be queued again.

The rest of this pipeline is Bash in pipeline.k. This part is Python because
tens of thousands of ARM calls have to run concurrently, be retried, and stay
under the subscription's write and List throttles, which SANs, volume groups
and volumes all share. The Azure SDK sends and retries the calls, and
RateLimitPolicy paces them.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import math
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from azure.core.credentials_async import AsyncTokenCredential
from azure.core.exceptions import AzureError, ResourceNotFoundError
from azure.core.pipeline import PipelineRequest, PipelineResponse
from azure.core.pipeline.policies import AsyncHTTPPolicy
from azure.identity.aio import AzureCliCredential
from azure.mgmt.containerservice.aio import ContainerServiceClient
from azure.mgmt.elasticsan import models
from azure.mgmt.elasticsan.aio import ElasticSanMgmtClient
from azure.mgmt.elasticsan.aio.operations import (
    ElasticSansOperations,
    VolumeGroupsOperations,
)
from pyrate_limiter import Duration, Limiter, Rate


# Microsoft.ElasticSan throttles writes per subscription at roughly 3,600 per
# hour plus a short burst window. Stay under both: 3,000 per hour (the extra
# 10 s keeps the oldest write safely outside the service's own hour) and 10 per
# second.
WRITE_RATES = [Rate(10, Duration.SECOND), Rate(3_000, 3_610 * Duration.SECOND)]
# List calls have their own bucket (List_ObservationWindow_00:05:00), measured
# at about 100 per 5 minutes.
LIST_RATES = [Rate(90, 300 * Duration.SECOND)]
# How often the SDK retries a throttled or failed call. Untuned. Its default
# stops after 3 error responses; a List that runs out fails the whole run, so
# it gets 10: when ARM names no Retry-After, that is 7 minutes of backoff, more
# than one 5-minute List window.
RETRIES = 10

# Every SAN is created in this zone. Which zone is arbitrary: nodes in any zone
# of the region reach a SAN over the network.
AVAILABILITY_ZONE = "2"
# Base capacity sets the SAN's IOPS and throughput and costs more than
# extended capacity, so only 3 TiB of it is bought as headroom for concurrent
# attach and mount. Extended capacity covers the rest of the volumes' size.
BASE_SIZE_TIB = 3
# A round deletes Failed volumes, creates the ones not found and waits for the
# result. The first round is the initial creation, the rest are repairs: ARM
# accepts a volume and then reports it Failed often enough to need them. In a
# run of 100 volumes, 12 were Failed after the first round and the second
# repaired them all. 5 is an untuned bound that ends a run nothing can repair.
WRITE_ROUNDS = 5
# How long one wait_for_states call waits for accepted writes to finish.
# Untuned: the whole run of 100 volumes, SAN creation included, took under 6
# minutes. Volumes still not finished after it go to the next round.
WAIT_TIMEOUT_SECONDS = 1_800
# Each poll costs one List call per volume group that still has pending volumes.
WAIT_POLL_SECONDS = 20

# Volume index i lives in SAN i // 20,000, volume group i % 20,000 // 100. Every
# Azure and Kubernetes name derives from this, so it must not change while
# clusters provisioned with it still exist.
VOLUME_GROUPS_PER_SAN = 200
VOLUMES_PER_GROUP = 100
VOLUMES_PER_SAN = VOLUME_GROUPS_PER_SAN * VOLUMES_PER_GROUP
VOLUME_SIZE_GIB = 1

# What Volume.state holds. The first three are this file's own; the last two
# are the ARM provisioningState values that reconcile acts on. Any other
# provisioningState (Creating, Deleting, ...) is stored as ARM spells it.
UNKNOWN = "Unknown"  # not listed yet
NOT_FOUND = "NotFound"  # absent from the last List of its volume group
SUBMITTED = "Submitted"  # ARM accepted its creation or deletion; not listed since
SUCCEEDED = "Succeeded"
FAILED = "Failed"


class RateLimitPolicy(AsyncHTTPPolicy):
    """Makes every Elastic SAN write and List call wait for a limiter slot.

    The client runs it once per attempt, so a retry waits for a new slot and
    callers send as many requests concurrently as they like.
    """

    def __init__(self, write_limiter: Limiter, list_limiter: Limiter):
        self.write_limiter = write_limiter
        self.list_limiter = list_limiter

    async def send(self, request: PipelineRequest) -> PipelineResponse:
        if request.http_request.method in ("PUT", "DELETE"):
            await self.write_limiter.try_acquire_async()
        # The volumes of a volume group, the only List this file sends. Every
        # page of it has this path.
        elif request.http_request.url.split("?")[0].endswith("/volumes"):
            await self.list_limiter.try_acquire_async()
        return await self.next.send(request)


@dataclass
class Cluster:
    uid: str
    node_resource_group: str
    location: str
    # The node pools' subnets, the only ones the volume groups admit. Never
    # empty: read_cluster rejects a cluster on an AKS-managed virtual network.
    subnet_ids: list[str]


async def read_cluster(
    aks: ContainerServiceClient, resource_group: str, name: str
) -> Cluster:
    cluster = await aks.managed_clusters.get(resource_group, name)
    subnet_ids = sorted(
        {
            pool.vnet_subnet_id
            for pool in cluster.properties.agent_pool_profiles
            if pool.vnet_subnet_id
        }
    )
    if not subnet_ids:
        # A volume group admits only the subnets named in its rules, and a
        # managed virtual network gives none to name, so no Pod could ever
        # mount the volumes.
        raise ValueError(
            f"cluster {name} is on an AKS-managed virtual network; create the "
            "cluster with its own subnet (az aks create --vnet-subnet-id)"
        )
    return Cluster(
        uid=cluster.properties.resource_uid,
        node_resource_group=cluster.properties.node_resource_group,
        location=cluster.location,
        subnet_ids=subnet_ids,
    )


@dataclass
class Volume:
    index: int
    resource_group: str
    san_index: int
    san_name: str
    state: str = UNKNOWN
    storage_target: models.IscsiTargetInfo | None = None

    @property
    def group_index(self) -> int:
        return self.index % VOLUMES_PER_SAN // VOLUMES_PER_GROUP

    @property
    def group_name(self) -> str:
        return f"vg-{self.group_index:03d}"

    @property
    def group_path(self) -> tuple[str, str, str]:
        """What the SDK's operations take to name the volume group."""
        return (self.resource_group, self.san_name, self.group_name)

    @property
    def name(self) -> str:
        return f"vol-{self.index % VOLUMES_PER_GROUP:04d}"

    @property
    def path(self) -> tuple[str, str, str, str]:
        return (*self.group_path, self.name)


def plan_volumes(cluster: Cluster, volume_total: int) -> list[Volume]:
    """One Volume per index in [0, volume_total).

    Names depend only on the index, so every run maps an index to the same
    SAN, volume group and volume.
    """
    cluster_digest = hashlib.sha256(cluster.uid.encode()).hexdigest()[:8]
    volumes = []
    for index in range(volume_total):
        san_index = index // VOLUMES_PER_SAN
        volumes.append(
            Volume(
                index=index,
                resource_group=cluster.node_resource_group,
                san_index=san_index,
                san_name=f"tel-esan-{cluster_digest}-{san_index:02d}",
            )
        )
    return volumes


async def ensure_parent(
    operations: ElasticSansOperations | VolumeGroupsOperations,
    path: tuple[str, ...],
    resource: models.ElasticSan | models.VolumeGroup,
) -> None:
    """Create the SAN or volume group unless it already exists.

    An existing one is used as it is; its settings are not compared to
    `resource`.
    """
    try:
        await operations.get(*path)
    except ResourceNotFoundError:
        print(f"[create] {'/'.join(path)}", flush=True)
        poller = await operations.begin_create(*path, resource)
        await poller.result()


async def ensure_parents(
    sans: ElasticSanMgmtClient, cluster: Cluster, volumes: list[Volume]
) -> None:
    """Ensure every SAN, then every volume group, the volumes live in."""
    # 1,024 GiB per TiB; 20,000 one-GiB volumes need 20 TiB.
    total_size_tib = math.ceil(VOLUMES_PER_SAN * VOLUME_SIZE_GIB / 1_024)
    san = models.ElasticSan(
        location=cluster.location,
        tags={
            "telescopeManagedBy": "elastic-san-static-scale",
            "telescopeClusterUid": cluster.uid,
        },
        properties=models.ElasticSanProperties(
            sku=models.Sku(name="Premium_LRS", tier="Premium"),
            base_size_ti_b=BASE_SIZE_TIB,
            extended_capacity_size_ti_b=total_size_tib - BASE_SIZE_TIB,
            availability_zones=[AVAILABILITY_ZONE],
        ),
    )
    # volumes[i] has index i, so every 20,000th volume is the first of a SAN and
    # every 100th the first of a volume group: one check per SAN and per
    # volume group. The first two names of a group path are the resource group
    # and the SAN.
    for volume in volumes[::VOLUMES_PER_SAN]:
        await ensure_parent(sans.elastic_sans, volume.group_path[:2], san)
    # Only the cluster's node subnets can reach the volumes.
    group = models.VolumeGroup(
        properties=models.VolumeGroupProperties(
            protocol_type="iSCSI",
            encryption="EncryptionAtRestWithPlatformKey",
            network_acls=models.NetworkRuleSet(
                virtual_network_rules=[
                    models.VirtualNetworkRule(
                        virtual_network_resource_id=subnet_id, action="Allow"
                    )
                    for subnet_id in cluster.subnet_ids
                ]
            ),
        )
    )
    for volume in volumes[::VOLUMES_PER_GROUP]:
        await ensure_parent(sans.volume_groups, volume.group_path, group)


async def delete_volumes(sans: ElasticSanMgmtClient, volumes: list[Volume]) -> None:
    """Start the deletion of every volume; RateLimitPolicy paces the calls.

    A volume whose deletion ARM accepts becomes SUBMITTED. One whose call still
    fails after the SDK's retries is logged and keeps its state, so the next
    reconcile round tries it again.
    """

    async def delete_one(volume: Volume) -> None:
        try:
            # Without polling: wait_for_states reads the outcome of all the deletions
            # with one List per volume group instead of one poller per volume.
            await sans.volumes.begin_delete(*volume.path, polling=False)
        except AzureError as error:
            print(f"[delete-error] {'/'.join(volume.path)}: {error}", flush=True)
            return
        volume.state = SUBMITTED

    await asyncio.gather(*(delete_one(volume) for volume in volumes))


async def create_volumes(sans: ElasticSanMgmtClient, volumes: list[Volume]) -> None:
    """Start the creation of every volume; RateLimitPolicy paces the calls.

    As in delete_volumes, a volume that ARM accepts becomes SUBMITTED and one
    whose call fails keeps its state.
    """
    accepted = 0

    async def create_one(volume: Volume) -> None:
        nonlocal accepted
        try:
            # Without polling, as in delete_volumes.
            await sans.volumes.begin_create(
                *volume.path,
                models.Volume(
                    properties=models.VolumeProperties(size_gi_b=VOLUME_SIZE_GIB)
                ),
                polling=False,
            )
        except AzureError as error:
            print(f"[create-error] {'/'.join(volume.path)}: {error}", flush=True)
            return
        volume.state = SUBMITTED
        accepted += 1
        # Progress every 500 volumes: about six lines per hour-long window.
        if accepted % 500 == 0 or accepted == len(volumes):
            print(f"[create] {accepted}/{len(volumes)} volumes", flush=True)

    await asyncio.gather(*(create_one(volume) for volume in volumes))


async def wait_for_states(
    sans: ElasticSanMgmtClient, volumes: list[Volume], states: tuple[str, ...]
) -> None:
    """Read the volumes' states from ARM, again and again until each is in one
    of `states`.

    Returns at the timeout as well, leaving stragglers in whatever state they
    were last seen; the reconcile loop decides what to do with them.
    """
    deadline = time.monotonic() + WAIT_TIMEOUT_SECONDS
    pending = volumes
    while pending:
        by_group: dict[tuple[str, str, str], list[Volume]] = defaultdict(list)
        for volume in pending:
            by_group[volume.group_path].append(volume)
        # One List call per volume group instead of one GET per volume.
        for group_path, group_volumes in by_group.items():
            listed = {
                item.name: item.properties
                async for item in sans.volumes.list_by_volume_group(*group_path)
            }
            for volume in group_volumes:
                properties = listed.get(volume.name)
                if properties is None:
                    volume.state = NOT_FOUND
                else:
                    # By its JSON name, which gives the plain string; the
                    # attribute is an enum for the states the SDK knows.
                    volume.state = properties["provisioningState"]
                    volume.storage_target = properties.storage_target
        pending = [volume for volume in pending if volume.state not in states]
        if not pending or time.monotonic() >= deadline:
            return
        print(
            f"[wait] {len(pending)} volumes not yet {'/'.join(states)}",
            flush=True,
        )
        await asyncio.sleep(WAIT_POLL_SECONDS)


async def reconcile(sans: ElasticSanMgmtClient, volumes: list[Volume]) -> None:
    """Drive every volume to Succeeded, recreating the ones ARM failed."""
    # Nothing is written yet; this reads what exists. A run that is queued
    # again finds the volumes of the earlier run, waits for the ones still in
    # progress and keeps the Succeeded ones. On a new cluster every volume is
    # NotFound.
    await wait_for_states(sans, volumes, (SUCCEEDED, FAILED, NOT_FOUND))
    for round_number in range(1, WRITE_ROUNDS + 1):
        unfinished = [volume for volume in volumes if volume.state != SUCCEEDED]
        if not unfinished:
            return
        states = Counter(volume.state for volume in unfinished)
        print(f"[reconcile] round={round_number} unfinished={dict(states)}", flush=True)

        failed = [volume for volume in unfinished if volume.state == FAILED]
        await delete_volumes(sans, failed)
        # Only the deletions ARM accepted; the others are still Failed.
        await wait_for_states(
            sans,
            [volume for volume in failed if volume.state == SUBMITTED],
            (NOT_FOUND,),
        )
        await create_volumes(
            sans, [volume for volume in unfinished if volume.state == NOT_FOUND]
        )
        # Not the volumes whose creation ARM did not accept: they are still
        # NotFound and the next round creates them.
        await wait_for_states(
            sans,
            [volume for volume in unfinished if volume.state != NOT_FOUND],
            (SUCCEEDED, FAILED),
        )

    unfinished = [volume for volume in volumes if volume.state != SUCCEEDED]
    if unfinished:
        for volume in unfinished:
            print(
                f"[unfinished] {'/'.join(volume.path)} state={volume.state}",
                flush=True,
            )
        raise RuntimeError(
            f"failed to repair {len(unfinished)} volumes after {WRITE_ROUNDS} rounds"
        )


def format_volume_line(cluster: Cluster, volume: Volume) -> str:
    """The volume as the bind step reads it, tab-separated: index, Kubernetes
    namespace, name suffix of its PV and PVC, SAN name, CSI volume handle,
    target IQN, target portal. Objects on existing clusters are found by these
    names, so the mapping must not change."""
    target = volume.storage_target
    if not target:
        raise RuntimeError(f"{'/'.join(volume.path)} has no storage target")
    group_suffix = f"san-{volume.san_index:03d}-group-{volume.group_index:03d}"
    # The form the Elastic SAN CSI driver parses.
    volume_handle = (
        f"{cluster.node_resource_group}#{volume.san_name}"
        f"#{volume.group_name}#{volume.name}"
    ).lower()
    # 3260 is the standard iSCSI port, which ARM omits on some responses.
    portal = f"{target.target_portal_hostname}:{target.target_portal_port or 3260}"
    columns = (
        str(volume.index),
        f"telescope-esan-{group_suffix}",
        f"{group_suffix}-volume-{volume.index % VOLUMES_PER_GROUP:04d}",
        volume.san_name,
        volume_handle,
        target.target_iqn,
        portal,
    )
    return "\t".join(columns) + "\n"


async def provision(
    args: argparse.Namespace,
    credential: AsyncTokenCredential,
    rate_limit_policy: RateLimitPolicy,
    **client_options: object,
) -> None:
    """`client_options` go to both SDK clients; the tests pass a transport."""
    # /subscriptions/<subscription>/resourceGroups/<group>/providers
    # /Microsoft.ContainerService/managedClusters/<name>
    _, _, subscription_id, _, resource_group, *_, name = args.cluster_id.split("/")
    async with (
        ContainerServiceClient(credential, subscription_id, **client_options) as aks,
        ElasticSanMgmtClient(
            credential,
            subscription_id,
            per_retry_policies=[rate_limit_policy],
            retry_status=RETRIES,
            retry_total=RETRIES,
            # What a SAN or volume group creation waits between polls when ARM
            # names no Retry-After. The SDK's 30 s would add up over the 200
            # volume groups of a SAN.
            polling_interval=10,
            **client_options,
        ) as sans,
    ):
        cluster = await read_cluster(aks, resource_group, name)
        volumes = plan_volumes(cluster, args.volume_total)
        await ensure_parents(sans, cluster, volumes)
        await reconcile(sans, volumes)
    args.volumes_file.write_text(
        "".join(format_volume_line(cluster, volume) for volume in volumes)
    )


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--cluster-id", required=True, help="AKS ARM resource ID")
    parser.add_argument(
        "--volume-total",
        type=int,
        required=True,
        help="how many volumes the cluster ends up with",
    )
    parser.add_argument(
        "--volumes-file",
        type=Path,
        required=True,
        help="file to write, one line per volume",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    asyncio.run(
        provision(
            parse_arguments(),
            # The token of the pipeline's `az login`.
            AzureCliCredential(),
            RateLimitPolicy(Limiter(WRITE_RATES), Limiter(LIST_RATES)),
        )
    )
