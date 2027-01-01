import azure_pipelines.ap
import azure_pipelines.ap.jobs.job
import azure_pipelines.ap.steps
import lib.const

QUERY_ID = "e661f25c-8206-4470-81c5-b00eeb346635"
KUBERNETES_VERSION = "1.35.0"
SYSTEM_SKUS = "Standard_D4s_v5 Standard_D4as_v5 Standard_D4ps_v5"
CONTROL_SKUS = " ".join(["Standard_D${n}${series}_v5" for series in ["s", "as", "ps"] for n in [2, 4, 8, 16, 32, 64]])
# Linux manifests from the onboarding probe's Python OCI index.
PROBE_X64 = "public.ecr.aws/docker/library/python@sha256:05a994d2344eb364cc186910f4fc8786a38215f39f00d0acc25bff33a08f4177"
PROBE_ARM64 = "public.ecr.aws/docker/library/python@sha256:c61cffc3bacb94ed026ff8b45d5114b7693dd0420baca0a1ace0e3d0ce9035fd"

output = ap.Pipeline {
    parameters = [
        ap.Parameter {
            name = "adoQueryId"
            type = "string"
            default = QUERY_ID
        },
        # A configured pipeline variable supplies this when the parameter is empty.
        ap.Parameter {
            name = "boardsReviewerId"
            type = "string"
            default = ""
        },
        ap.Parameter {
            name = "manualRequest"
            type = "string"
            default = ""
        },
        ap.Parameter {
            name = "dryRun"
            type = "boolean"
            default = True
        },
        ap.Parameter {
            name = "postBoardsNotifications"
            type = "boolean"
            default = False
        },
    ]

    trigger = "none"
    pr = "none"

    # Editable defaults; the pipeline and service connection must be configured
    # in Azure DevOps before this schedule can run. Update the branch after merge.
    schedules = [ap.Cron {
        cron = "0 0 * * *"
        displayName = "Daily 00:00 UTC read-only discovery"
        branches = {include = ["allenwen/aks-vm-sku-onboarding-v2"]}
        always = True
    }]

    pool = ap.PoolFull {
        name = const.DEFAULT_POOL
    }

    jobs = [job.Job {
        job = "Onboarding"
        displayName = "Discover and exercise AKS SKU families"
        timeoutInMinutes = 1440
        cancelTimeoutInMinutes = 120
        steps = [steps.Task {
            task = "KubeloginInstaller@0"
            displayName = "Install kubelogin for AKS authentication"
            condition = "and(succeeded(), eq('\${{ parameters.dryRun }}', 'False'))"
            inputs = {
                kubeloginVersion = "0.2.23"
            }
        }, steps.Task {
            task = "AzureCLI@2"
            displayName = "Inspect Boards or run three paired AKS rounds and cleanup"
            inputs = {
                azureSubscription = const.DEFAULT_SERVICE_CONNECTION
                scriptType = "bash"
                scriptLocation = "inlineScript"
                inlineScript = """
set -euo pipefail
case "$DRY_RUN" in
  True|true) operation=inspect-query ;;
  False|false) operation=run-query ;;
  *) exit 2 ;;
esac
if [[ "$POST_NOTIFICATIONS" != "False" && "$POST_NOTIFICATIONS" != "false" ]]; then
  echo "Boards notifications are not implemented." >&2
  exit 2
fi
if [[ -z "$BOARDS_REVIEWER_ID" ]]; then
  BOARDS_REVIEWER_ID="$CONFIGURED_BOARDS_REVIEWER_ID"
fi
cd "$(Build.SourcesDirectory)"
exec python3 -B kcl/aks_vm_sku_onboarding/scripts/cli.py "$operation" \\
  --query-id "$ADO_QUERY_ID" --reviewer-id "$BOARDS_REVIEWER_ID"
"""
            }
            env = {
                ADO_QUERY_ID = "\${{ parameters.adoQueryId }}"
                SKU_MANUAL_REQUEST = "\${{ parameters.manualRequest }}"
                SKU_RUN_REASON = "$(Build.Reason)"
                BOARDS_REVIEWER_ID = "\${{ parameters.boardsReviewerId }}"
                CONFIGURED_BOARDS_REVIEWER_ID = "$(AKS_VM_BOARDS_REVIEWER_ID)"
                AKS_VM_BOARDS_READER_ID = "$(AKS_VM_BOARDS_READER_ID)"
                DRY_RUN = "\${{ parameters.dryRun }}"
                AKS_VERSION = KUBERNETES_VERSION
                AKS_SYSTEM_SKUS = SYSTEM_SKUS
                AKS_CONTROL_SKUS = CONTROL_SKUS
                AKS_VM_PROBE_X64 = PROBE_X64
                AKS_VM_PROBE_ARM64 = PROBE_ARM64
                AKS_SKU_EVIDENCE = "$(Agent.TempDirectory)/sku-$(System.JobId)"
                POST_NOTIFICATIONS = "\${{ parameters.postBoardsNotifications }}"
            }
        }, steps.Task {
            task = "PublishPipelineArtifact@1"
            displayName = "Retain private AKS evidence"
            condition = "and(always(), eq('\${{ parameters.dryRun }}', 'False'), eq(variables['SkuEvidenceReady'], 'true'))"
            inputs = {
                targetPath = "$(Agent.TempDirectory)/sku-$(System.JobId)"
                artifact = "sku-$(System.JobId)"
            }
        }]
    }]
}
