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
UUID is not a credential: the service connection must be authorized for ADO
and authenticate as that reviewer. This identity requirement and the source
skill's ordinary-user Kubernetes authentication must be resolved before
enabling live tests.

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
queue-time overrides. Configure an ADO exclusive lock and require all other
allocators to use the same existing blob `aks-sku-locks/campaign`. Grant the
connection lease access, subscription-wide inventory, AKS lifecycle, Boards
and non-admin kubeconfig access. Confirm Entra group authorization and that
the Linux agent has az, kubectl, kubelogin, ssh-keygen and Python 3.11+.
Each item's `AKS-SKU-TEST` block supplies `subscription`, `region` or ordered
`regions`, `skuFamilies`, `dependencyDueDate`, `maxAvailableQuota` and optional
`scheduledWindow`. The planner resolves the smallest matching unrestricted
size in the regional Compute catalog. No per-SKU variable is needed. Compute
availability does not guarantee AKS acceptance. `pipeline.k` defines the live
query, Kubernetes patch, system sizes, control candidates and image references.
Use a patch supported in the requested regions. The protected image references
must resolve to approved architecture-specific Python images.

Set these protected ADO variables once per environment (not queue-time inputs):

| Variable | Value |
| --- | --- |
| `AKS_VM_ALLOWED_SCOPES` | Space-separated `<subscription-guid>:<region>` pairs. All requested alternatives must be authorized. |
| `AKS_VM_MAX_CORES` | Positive combined peak vCPU cap including both system pools. |
| `AKS_VM_TENANT` | Expected Azure tenant GUID. |
| `AKS_VM_ADMIN_GROUP` | Approved Entra group object GUID. |
| `AKS_VM_LOCK_ACCOUNT` | Storage account containing the shared lease blob. |
| `AKS_VM_PROBE_X64` / `AKS_VM_PROBE_ARM64` | Set each needed architecture to `<registry>/python@sha256:<64 lowercase hex digits>`. |
| `AKS_VM_LIVE` | Set `true` only after review. Live execution also requires `dryRun=false`. |

Restrict the first campaign to one approved item. Allow up to
100 probe nodes plus six system nodes. The pipeline publishes per-arm JSONL
receipts, not a qualification verdict. Confirm artifact permissions and retention.
On agent loss or uncertain writes the infinite lease may remain held. Inspect
the logged group IDs, operations, quota and credentials before authorizing
recovery or releasing the lease. Never delete a node resource group directly.
Automatic recovery from agent loss and post-deletion quota reconciliation
are not implemented. A failed ownership check can leave resources billing.

Local offline tests:

```bash
python3 -B -m unittest discover -s kcl/aks_vm_sku_onboarding/tests -p 'test_*.py' -v
```
