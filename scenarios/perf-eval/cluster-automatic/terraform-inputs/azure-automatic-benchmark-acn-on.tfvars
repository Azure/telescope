scenario_type  = "perf-eval"
scenario_name  = "cluster-automatic"
deletion_delay = "2h"
owner          = "aks"
aks_cli_config_list = [
  {
    role                          = "automatic"
    aks_name                      = "automatic"
    sku_tier                      = "Standard"
    use_aks_preview_cli_extension = true
    grant_rbac_permissions        = true
    extra_node_pool = [
      {
        name       = "cl2"
        node_count = 1
        vm_size    = "Standard_D4_v5"
        optional_parameters = [
          {
            name  = "labels"
            value = "workload=cl2"
          },
          {
            name  = "node-taints"
            value = "workload=cl2:NoSchedule"
          }
        ]
      }
    ]
    optional_parameters = [
      {
        name  = "sku"
        value = "automatic" # Enable automatic
      },
      {
        name  = "zones"
        value = "1 2 3" # Must add all zones since: Managed cluster 'Automatic' SKU should enable 'AvailabilityZones' feature with recommended values
      },
      {
        name = "enable-acns" # enable ACNs
        value = ""
      }
    ]
  }
]