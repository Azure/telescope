#!/usr/bin/env python3
"""Create the Elastic SAN volumes for one range of volume indexes.

For the index range [--volume-total, --volume-target-total) this creates the
SANs and volume groups that do not exist yet in the cluster's node resource
group, open to the cluster's node subnets, drives every volume to Succeeded
(deleting and recreating the ones ARM failed), and writes one line per volume
to --volumes-file for the pipeline's bind step. Volumes that already exist are
left alone, so a failed run can be queued again with the same target.

The rest of this pipeline is Bash in pipeline.k. This part is Python because
tens of thousands of ARM calls have to run concurrently, be retried, and stay
under the subscription's write and List throttles, which SANs, volume groups
and volumes all share. arm_client.py does the retrying and the pacing; this
file decides what to create.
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
from typing import Any

import aiohttp

from arm_client import ARM_ENDPOINT, ArmClient, ArmError


AKS_API_VERSION = "2024-09-01"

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
# How long one settle waits for accepted writes to finish. Untuned: the whole
# run of 100 volumes, SAN creation included, took under 6 minutes. Volumes
# still unsettled after it go to the next round.
SETTLE_TIMEOUT_SECONDS = 1_800
# Each poll costs one List call per volume group that still has pending volumes.
SETTLE_POLL_SECONDS = 20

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
SUBMITTED = "Submitted"  # PUT or DELETE accepted, not listed again yet
SUCCEEDED = "Succeeded"
FAILED = "Failed"


@dataclass
class Cluster:
    uid: str
    subscription_id: str
    node_resource_group: str
    location: str
    # The node pools' subnets, the only ones the volume groups admit. Never
    # empty: read_cluster rejects a cluster on an AKS-managed virtual network.
    subnet_ids: list[str]


async def read_cluster(client: ArmClient, cluster_id: str) -> Cluster:
    cluster = await client.request(
        "GET", f"{ARM_ENDPOINT}{cluster_id}?api-version={AKS_API_VERSION}"
    )
    properties = cluster["properties"]
    subnet_ids = sorted(
        {
            pool["vnetSubnetID"]
            for pool in properties["agentPoolProfiles"]
            if pool.get("vnetSubnetID")
        }
    )
    if not subnet_ids:
        # A volume group admits only the subnets named in its rules, and a
        # managed virtual network gives none to name, so no Pod could ever
        # mount the volumes.
        raise ValueError(
            f"{cluster_id} is on an AKS-managed virtual network; create the "
            "cluster with its own subnet (az aks create --vnet-subnet-id)"
        )
    return Cluster(
        uid=properties["resourceUID"],
        # /subscriptions/<subscription>/resourceGroups/...
        subscription_id=cluster_id.split("/")[2],
        node_resource_group=properties["nodeResourceGroup"],
        location=cluster["location"],
        subnet_ids=subnet_ids,
    )


@dataclass
class Volume:
    index: int
    san_index: int
    san_name: str
    san_id: str
    state: str = UNKNOWN
    storage_target: dict[str, Any] | None = None

    @property
    def group_index(self) -> int:
        return self.index % VOLUMES_PER_SAN // VOLUMES_PER_GROUP

    @property
    def group_name(self) -> str:
        return f"vg-{self.group_index:03d}"

    @property
    def group_id(self) -> str:
        return f"{self.san_id}/volumeGroups/{self.group_name}"

    @property
    def name(self) -> str:
        return f"vol-{self.index % VOLUMES_PER_GROUP:04d}"

    @property
    def id(self) -> str:
        return f"{self.group_id}/volumes/{self.name}"


def plan_volumes(
    cluster: Cluster, volume_total: int, volume_target_total: int
) -> list[Volume]:
    """One Volume per index in [volume_total, volume_target_total).

    Names depend only on the index, so every run maps an index to the same
    SAN, volume group and volume.
    """
    cluster_digest = hashlib.sha256(cluster.uid.encode()).hexdigest()[:8]
    volumes = []
    for index in range(volume_total, volume_target_total):
        san_index = index // VOLUMES_PER_SAN
        san_name = f"tel-esan-{cluster_digest}-{san_index:02d}"
        san_id = (
            f"/subscriptions/{cluster.subscription_id}"
            f"/resourceGroups/{cluster.node_resource_group}"
            f"/providers/Microsoft.ElasticSan/elasticSans/{san_name}"
        )
        volumes.append(
            Volume(
                index=index,
                san_index=san_index,
                san_name=san_name,
                san_id=san_id,
            )
        )
    return volumes


async def ensure_parent(
    client: ArmClient, resource_id: str, body: dict[str, Any]
) -> None:
    """Create the SAN or volume group unless it already exists.

    An existing one is used as it is; its settings are not compared to `body`.
    """
    try:
        await client.wait_succeeded(resource_id)
    except ArmError as error:
        if error.status != 404:
            raise
        print(f"[create] {resource_id}", flush=True)
        await client.request("PUT", resource_id, body)
        await client.wait_succeeded(resource_id)


async def ensure_parents(
    client: ArmClient, cluster: Cluster, volumes: list[Volume]
) -> None:
    """Ensure every SAN, then every volume group, the volumes live in."""
    # 1,024 GiB per TiB; 20,000 one-GiB volumes need 20 TiB.
    total_size_tib = math.ceil(VOLUMES_PER_SAN * VOLUME_SIZE_GIB / 1_024)
    san_body = {
        "location": cluster.location,
        "tags": {
            "telescopeManagedBy": "elastic-san-static-scale",
            "telescopeClusterUid": cluster.uid,
        },
        "properties": {
            "sku": {"name": "Premium_LRS", "tier": "Premium"},
            "baseSizeTiB": BASE_SIZE_TIB,
            "extendedCapacitySizeTiB": total_size_tib - BASE_SIZE_TIB,
            "availabilityZones": [AVAILABILITY_ZONE],
        },
    }
    for san_id in dict.fromkeys(volume.san_id for volume in volumes):
        await ensure_parent(client, san_id, san_body)
    # Only the cluster's node subnets can reach the volumes.
    group_body = {
        "properties": {
            "protocolType": "iSCSI",
            "encryption": "EncryptionAtRestWithPlatformKey",
            "networkAcls": {
                "virtualNetworkRules": [
                    {"id": subnet_id, "action": "Allow"}
                    for subnet_id in cluster.subnet_ids
                ]
            },
        }
    }
    for group_id in dict.fromkeys(volume.group_id for volume in volumes):
        await ensure_parent(client, group_id, group_body)


async def write(
    client: ArmClient,
    method: str,
    volumes: list[Volume],
    body: dict[str, Any] | None = None,
) -> None:
    """Send one PUT or DELETE per volume; ArmClient's limiter paces them.

    A write that still fails after ArmClient's retries is logged and the
    volume keeps its state, so the next reconcile round tries it again.
    """
    done = 0

    async def write_one(volume: Volume) -> None:
        nonlocal done
        try:
            await client.request(method, volume.id, body)
        except (ArmError, aiohttp.ClientError, asyncio.TimeoutError) as error:
            print(f"[write-error] {method} {volume.id}: {error}", flush=True)
            return
        volume.state = SUBMITTED
        done += 1
        # Progress every 500 writes: about six lines per hour-long window.
        if done % 500 == 0 or done == len(volumes):
            print(f"[write] {method} {done}/{len(volumes)}", flush=True)

    await asyncio.gather(*(write_one(volume) for volume in volumes))


async def settle(
    client: ArmClient, volumes: list[Volume], settled_states: tuple[str, ...]
) -> None:
    """Refresh the volumes from ARM until each is in one of `settled_states`.

    Returns at the timeout as well, leaving stragglers in whatever state they
    were last seen; the reconcile loop decides what to do with them.
    """
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    pending = volumes
    while pending:
        by_group: dict[str, list[Volume]] = defaultdict(list)
        for volume in pending:
            by_group[volume.group_id].append(volume)
        # One List call per volume group instead of one GET per volume.
        for group_id, group_volumes in by_group.items():
            listed = {
                item["name"]: item["properties"]
                for item in await client.list_all(f"{group_id}/volumes")
            }
            for volume in group_volumes:
                properties = listed.get(volume.name)
                if properties is None:
                    volume.state = NOT_FOUND
                else:
                    volume.state = properties["provisioningState"]
                    volume.storage_target = properties.get("storageTarget")
        pending = [volume for volume in pending if volume.state not in settled_states]
        if not pending or time.monotonic() >= deadline:
            return
        print(
            f"[settle] waiting for {len(pending)} volumes to reach "
            f"{'/'.join(settled_states)}",
            flush=True,
        )
        await asyncio.sleep(SETTLE_POLL_SECONDS)


async def reconcile(
    client: ArmClient, volumes: list[Volume], volume_body: dict[str, Any]
) -> None:
    """Drive every volume to Succeeded, recreating the ones ARM failed."""
    await settle(client, volumes, (SUCCEEDED, FAILED, NOT_FOUND))
    for round_number in range(1, WRITE_ROUNDS + 1):
        unfinished = [volume for volume in volumes if volume.state != SUCCEEDED]
        if not unfinished:
            return
        states = Counter(volume.state for volume in unfinished)
        print(f"[reconcile] round={round_number} unfinished={dict(states)}", flush=True)

        failed = [volume for volume in unfinished if volume.state == FAILED]
        await write(client, "DELETE", failed)
        await settle(
            client,
            [volume for volume in failed if volume.state == SUBMITTED],
            (NOT_FOUND,),
        )
        await write(
            client,
            "PUT",
            [volume for volume in unfinished if volume.state == NOT_FOUND],
            volume_body,
        )
        await settle(
            client,
            [volume for volume in unfinished if volume.state != NOT_FOUND],
            (SUCCEEDED, FAILED),
        )

    unfinished = [volume for volume in volumes if volume.state != SUCCEEDED]
    if unfinished:
        for volume in unfinished:
            print(f"[unfinished] {volume.id} state={volume.state}", flush=True)
        raise RuntimeError(
            f"failed to repair {len(unfinished)} volumes after {WRITE_ROUNDS} rounds"
        )


def volumes_file_line(cluster: Cluster, volume: Volume) -> str:
    """The volume as the bind step reads it, tab-separated: index, Kubernetes
    namespace, name suffix of its PV and PVC, SAN name, CSI volume handle,
    target IQN, target portal. Objects on existing clusters are found by these
    names, so the mapping must not change."""
    target = volume.storage_target
    if not target:
        raise RuntimeError(f"{volume.id} has no storage target")
    group_suffix = f"san-{volume.san_index:03d}-group-{volume.group_index:03d}"
    # The form the Elastic SAN CSI driver parses.
    volume_handle = (
        f"{cluster.node_resource_group}#{volume.san_name}"
        f"#{volume.group_name}#{volume.name}"
    ).lower()
    # 3260 is the standard iSCSI port, which ARM omits on some responses.
    portal = f"{target['targetPortalHostname']}:{target.get('targetPortalPort', 3260)}"
    columns = (
        str(volume.index),
        f"telescope-esan-{group_suffix}",
        f"{group_suffix}-volume-{volume.index % VOLUMES_PER_GROUP:04d}",
        volume.san_name,
        volume_handle,
        target["targetIqn"],
        portal,
    )
    return "\t".join(columns) + "\n"


async def provision(client: ArmClient, args: argparse.Namespace) -> None:
    if args.volume_target_total < args.volume_total:
        raise ValueError(
            f"volume target total {args.volume_target_total} is below volumeTotal "
            f"{args.volume_total}; shrinking is not supported"
        )
    async with client:
        cluster = await read_cluster(client, args.cluster_id)
        volumes = plan_volumes(cluster, args.volume_total, args.volume_target_total)
        await ensure_parents(client, cluster, volumes)
        await reconcile(client, volumes, {"properties": {"sizeGiB": VOLUME_SIZE_GIB}})
    args.volumes_file.write_text(
        "".join(volumes_file_line(cluster, volume) for volume in volumes)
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
        help="first volume index to provision",
    )
    parser.add_argument(
        "--volume-target-total",
        type=int,
        required=True,
        help="volume index to stop before",
    )
    parser.add_argument(
        "--volumes-file",
        type=Path,
        required=True,
        help="file to write, one line per volume of the range",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    asyncio.run(provision(ArmClient(), parse_arguments()))
