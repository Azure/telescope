import azure_pipelines.ap
import azure_pipelines.ap.jobs.job
import azure_pipelines.ap.steps
import lib.const

output = ap.Pipeline {
    parameters = [
        ap.Parameter {
            name = "adoQueryId"
            type = "string"
            default = "e661f25c-8206-4470-81c5-b00eeb346635"
        },
        # A configured pipeline variable supplies this when the parameter is empty.
        ap.Parameter {
            name = "boardsReviewerId"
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
                BOARDS_REVIEWER_ID = "\${{ parameters.boardsReviewerId }}"
                CONFIGURED_BOARDS_REVIEWER_ID = "$(AKS_VM_BOARDS_REVIEWER_ID)"
                DRY_RUN = "\${{ parameters.dryRun }}"
                AKS_SKU_POLICY = "$(AKS_VM_SKU_POLICY)"
                AKS_SKU_EVIDENCE = "$(Agent.TempDirectory)/sku-$(System.JobId)"
                POST_NOTIFICATIONS = "\${{ parameters.postBoardsNotifications }}"
            }
        }, steps.Task {
            task = "PublishPipelineArtifact@1"
            displayName = "Retain private AKS evidence"
            condition = "and(always(), eq('\${{ parameters.dryRun }}', 'False'))"
            inputs = {
                targetPath = "$(Agent.TempDirectory)/sku-$(System.JobId)"
                artifact = "sku-$(System.JobId)"
            }
        }]
    }]
}
