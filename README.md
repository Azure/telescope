# Telescope V2

Telescope V2 uses [KCL](https://kcl-lang.io/) to define Azure DevOps benchmark pipelines as code. You write your pipeline logic in `.k` files, generate YAML from them, and register the resulting pipeline in Azure DevOps.

## Prerequisites

### Install KCL

```bash
wget -q https://kcl-lang.io/script/install-cli.sh -O - | /bin/bash
```

Verify the installation:

```bash
kcl version
```

### Install Telescope skills
#### Checkout Telescope v2
```bash
cd <REPOSITORY BASE>
git clone https://github.com/Azure/telescope.git
cd telescope
git checkout -b v2 origin/v2
```

#### Create a new repo
```bash
cd <REPOSITORY BASE>
mkdir my-benchmark
cd my-benchmark
git init
```

#### Create symbolic link to skills 
```bash
mkdir .agent
ln -s <REPOSITORY BASE>/telescope/.agent/skills .agent/skills
```

## Scenario 1: Write a Pipeline in Your Own Repo

Use this approach when you want to keep your pipeline definitions in a separate repository.

### 1. Initialize a KCL module

In your repo, create a directory for your pipeline and initialize a KCL module:

```bash
kcl mod init
```

Add the Telescope library as dependencies:

```bash
kcl mod add telescope --git https://github.com/Azure/telescope --tag v2.3.0
```

### 2. Write your pipeline

Create a `.k` file (e.g. `my-benchmark/pipeline.k`) and import the schemas you need. See the [Example Pipeline](kcl/example_pipeline) for details.

## Scenario 2: Write a Pipeline in This Repo

Use this approach when you want to pushlish your benchmarks to the public.

### 1. Create a pipeline folder

Create a new directory under `kcl/`:

```bash
mkdir kcl/my-pipeline
```

The `kcl.mod` at `kcl/kcl.mod` already has the dependencies configured, so your new pipeline can immediately import from `lib`.

### 2. Write your pipeline

Create `kcl/my-pipeline/pipeline.k` and import the library schemas.

The `lib/` directory provides reusable steps you can compose into your pipeline:

| Category | Function | Description |
|----------|----------|-------------|
| **Common** | `common.SetRunId()` | Generate a unique run ID for the pipeline |
| | `common.InstallPythonDependencies()` | Install Python deps from `modules/python/requirements.txt` |
| | `common.InstallKubeLogin()` | Install the latest kubelogin using the `telescope (1)` GitHub service connection for release lookups. Other projects can pass `gitHubConnection="my-connection"`. Authorize the pipeline to use that connection. |
| | `common.InstallKcl()` | Install the KCL CLI |
| | `common.UploadResult(...)` | Upload result JSON to Azure Blob Storage |
| **Azure** | `azure.Login(...)` | Authenticate and set subscription/region |
| | `azure.AzCli(...)` | Run any Azure CLI script |
| | `azure.CreateResourceGroup(...)` | Create a resource group |
| | `azure.DeleteResourceGroup(...)` | Delete a resource group (runs on `always()`) |
| | `azure.CreateNodePool(...)` | Add a node pool to a cluster |
| | `azure.GetCredentials(...)` | Download kubeconfig for a cluster |
| | `azure.WaitForClusterSucceeded(...)` | Poll until cluster is provisioned |
| | `azure.WaitForNodePoolSucceeded(...)` | Poll until node pool is provisioned |
| **Kubernetes** | `k8s.CreateKwokNodes(nodeCount, ...)` | Create and validate simulated nodes with KWOK using an Azure service connection |
| | `k8s.RunClusterLoader2(...)` | Deploy and run ClusterLoader2 workload |
| | `k8s.PrintCl2PodLogs(...)` | Print logs from CL2 pods |
| **Utilities** | `util.formatResult(resultJson)` | Wrap results in the Telescope ADX schema |
| | `util.escapeStr(s)` | Escape backslashes and quotes for shell embedding |

For a complete working example, see [`kcl/example_pipeline/pipeline.k`](kcl/example_pipeline/pipeline.k).

The example pipeline disables local AKS accounts and logs in through Microsoft
Entra ID with kubelogin, so Kubernetes steps run in authenticated `AzureCLI@2`
tasks. Its service connection identity needs the "Azure Kubernetes Service RBAC
Cluster Admin" role, granted once out of band, for example at subscription scope.

## Generate Pipeline YAML

Once your `.k` file is ready, generate the Azure DevOps YAML with the `/generate-yaml` skill, defined in the `.agent` folder.

## Register the Pipeline in Azure DevOps

After generating the YAML, register it as an Azure DevOps pipeline using the Azure CLI. You can use the `/telescope-pipeline` skill in the `.agent` folder.

## Split Large Pipeline YAML

Azure DevOps enforces a 2 MB limit on a single pipeline YAML file. If the generated YAML exceeds the limit, use `scripts/split_pipeline.py` to split it into smaller template files that reference each other.

The splitter walks the pipeline tree (`stages` → `jobs` → `steps`), finds the deepest oversized subtree, and greedily extracts items into sibling `*_N.yaml` files referenced via ADO template syntax (`$(Pipeline.Workspace)/s/<path>`).

```bash
python3 scripts/split_pipeline.py path/to/pipeline.yaml --repo-root .
```

Arguments:

| Flag | Description |
|------|-------------|
| `filepath` | Path to the pipeline YAML file to split (modified in place; new `*_N.yaml` files are written alongside it). |
| `--repo-root` | **Required.** Root of the repo. Template references are emitted as paths relative to this directory. |
| `--max-size` | Max file size in bytes. Defaults to `1048576` (1 MB). |
| `--max-files` | Max number of split files to produce. Defaults to `100`. |

The script raises an error (and cleans up any partial output) if the input is already under the limit or cannot be split further (e.g. a single step exceeds the limit).

# Store Results in Your Own Kusto Tables

If you want the results automatically ingested into your own Azure Data Explorer (Kusto) tables for querying and dashboarding, you can use the `/telescope-infra-setup` skill in the `.agent` folder to provision the full ingestion pipeline in your Azure subscription.
