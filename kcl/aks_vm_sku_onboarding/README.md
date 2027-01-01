# AKS VM SKU onboarding

**Dry run by default.** The opt-in `run-query` path creates billable Azure
resources. It is not yet qualified for unattended use. The scheduled default
does not allocate anything. Boards posting and Kusto ingestion remain off.

`pipeline.k` generates `pipeline.yaml`. It defines a tentative daily
00:00 UTC schedule on the development branch for **read-only intake**. No ADO
pipeline or scheduler is created by these local files. The schedule, branch,
and job duration must be reviewed before deployment.

The pipeline uses `Azure-for-Telescope-internal` and the `AKS-Telescope-Airlock`
pool. Set `boardsReviewerId` explicitly or configure the
`AKS_VM_BOARDS_REVIEWER_ID` pipeline variable for scheduled runs. The reviewer
UUID filters work-item assignees; it is not a credential. By default the
authenticated Boards reader must match that reviewer. For a separate service
principal, set protected, non-queue-time `AKS_VM_BOARDS_READER_ID` to its
**msazure Azure DevOps identity ID** (`connectionData.authenticatedUser.id`),
not its Entra client ID. The principal needs access to msazure, the shared
query, work items and comments in CloudNativeCompute. Copy personal queries
to Shared Queries, replace `@Me` with the intended assignee and use the new ID.
Throttled Boards GETs retry up to three times (5, 10, 20 seconds) within
the original 90-second read budget. Longer numeric Retry-After hints from
the CLI take precedence. Authorization failures are not retried.

The read-only `inspect-query` operation executes the saved query, reads each
item and comment history, and returns candidate, blocked or skipped statuses.
It does not prove a subscription is authorized, check live Azure inventory,
or grant permission to test. Trusted daily-result markers do not by themselves
authorize a new run; ambiguous or historical markers require reconciliation.

```bash
python3 -B kcl/aks_vm_sku_onboarding/scripts/cli.py inspect-query \
  --query-id <SAVED_QUERY_UUID> --reviewer-id <BOARDS_REVIEWER_UUID>
python3 -B kcl/aks_vm_sku_onboarding/scripts/cli.py inspect \
  --item-id <WORK_ITEM_ID> --reviewer-id <BOARDS_REVIEWER_UUID>
```

## Temporary manual handoff

For a single-family `AKS-VM-SKU-TEST` Feature, use the reviewer's existing
local Azure CLI login from the repository root:

```powershell
python -B .\kcl\aks_vm_sku_onboarding\scripts\cli.py manual-preview --query-id <query-guid> --reviewer-id <reviewer-guid> --item-id <id>
```

Paste only the resulting JSON into `manualRequest` in a manual Telescope run
within 30 minutes, with the same query and reviewer. Parameters are visible in
run history. Never paste tokens. Start with `dryRun=true`. Empty input keeps
normal discovery; scheduled runs cannot use this mode. The snapshot is not
authenticated by the agent. Restrict queue access to authorized operators and
require service-connection approval before live use. Review scope and cost
against Boards at approval. `dryRun=false` uses the service connection for Azure
only, without Boards reads or comments. Cancel manually if the item changes or
closes. These runs are not qualification evidence.

`report.py` formats an offline result into a consolidated HTML comment for
review. It does not authenticate, attest the supplied result, or post. The
`prepare-comment --report <JSON_PATH>` command prints the exact proposed text;
the JSON fields and supported status names are defined in `report.py`.
Any future posting must preview its recipients and exact text and obtain
explicit approval before sending.

`audit.py`, `evidence.py`, `qualification.py`, `quota.py`, and `runner.py`
provide offline building blocks only. Qualification replays supplied receipts;
audit checks captured observation structure; neither attests actual Azure
state. The deadline primitive is not wired to live worker processes.

`planning.py`, `paired.py`, and `cleanup.py` model candidate selection,
paired phases, and cleanup using supplied or simulated data. They are not wired
to the pipeline and must not be used as live Azure adapters. The cleanup
simulation assumes a persistent journal; that assumption is not part of the
approved daily design and must be replaced before production integration.

## Opt-in execution

`dryRun=false` selects `campaign.py` instead of `inspect-query`. It iterates
eligible items and families sequentially. `live_plan.py` selects one approved
representative per family and a matching control. `live_cluster.py` creates two
dedicated clusters. `live_phases.py` recreates the user pools and DaemonSets
each round, scales 0->1, proves one pod, scales 1->50, proves the original and
49 new pods, then scales to zero and requires no remaining probe nodes or pods.
There are three rounds per family per invocation, with a shared four-hour
deadline per pair. An error stops that family. Cleanup has separate deadlines.
The job stops new work after 21 hours; additional manual runs are new campaigns.

Before enabling, restrict branch, service connection, private artifacts and
queue-time overrides. Timeouts do not serialize runs. Two simultaneous starts
can both see empty inventory. Use an ADO exclusive lock on a shared protected
resource to serialize live runs. No storage lease is required.
Grant the connection subscription-wide inventory, AKS lifecycle, Boards
and non-admin kubeconfig access. Clusters use managed Entra authentication
and Azure RBAC. The service connection must already have data-plane access
to manage probe namespaces and workloads, read nodes and retrieve pod logs.
The pipeline neither assigns roles nor requests admin credentials. Confirm
the Linux agent has az, kubectl, ssh-keygen and Python 3.11+. For live runs,
`KubeloginInstaller@0` adds kubelogin 0.2.23 to PATH before Azure CLI starts.
The agent needs the cached version or access to GitHub releases.
Each item's `AKS-SKU-TEST` block supplies `subscription`, `region` or ordered
`regions`, `skuFamilies`, `dependencyDueDate`, `maxAvailableQuota` and optional
`scheduledWindow`. The subscription must match the onboarding-only constant
`board.ONBOARDING_SUBSCRIPTION`. A mismatch fails dry runs and stops live
campaigns before deployment. Regions come from the item in preference order
and must be valid Azure locations. The planner resolves the smallest matching unrestricted
size in the regional Compute catalog. No per-SKU variable is needed. Compute
availability does not guarantee AKS acceptance. Both modes use `adoQueryId`
from the run. KCL supplies the default saved query, Kubernetes patch, system
sizes, control candidates and image references. Preview the selected query
with `dryRun=true` before allocating resources for its eligible items.
Use a patch supported in the requested regions. The service connection's active
Azure tenant must match each target subscription. KCL pins the x64 and arm64
Linux manifests from the Python OCI index at
`public.ecr.aws/docker/library/python@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b`.
Confirm image approval, registry access and HTTPS egress to `www.microsoft.com`
before enabling live runs. No tenant or image pipeline variables are required.

`dryRun=false` is the only pipeline switch for billable execution. Restrict
queue permissions and configure ADO approvals on the service connection.
The item sets the per-family target vCPU ceiling. The paired ceiling is
`2 * maxAvailableQuota + 6 * system VM vCPUs` (up to three system nodes
per cluster). For a ceiling of 100 and four-vCPU system nodes this is 224.
There is no separate pipeline-wide spending cap. The planner compares actual
peak demand with regional and VM-family headroom before setup and each round.

Restrict the first campaign to one approved item. Allow up to
100 probe nodes plus six system nodes. The pipeline publishes per-arm JSONL
receipts, not a qualification verdict. Confirm artifact permissions and retention.
After agent loss or uncertain writes, inspect the logged group IDs, operations,
quota and credentials before restarting. Never delete a node resource group directly.
Automatic recovery from agent loss and post-deletion quota reconciliation
are not implemented. A failed ownership check can leave resources billing.

Local offline tests:

```bash
python3 -B -m unittest discover -s kcl/aks_vm_sku_onboarding/tests -p 'test_*.py' -v
```
