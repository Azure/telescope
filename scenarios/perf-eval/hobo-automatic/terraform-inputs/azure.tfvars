scenario_type  = "perf-eval"
scenario_name  = "hobo-automatic"
deletion_delay = "2h"
owner          = "aks"

aks_cli_config_list = [
  {
    role                          = "automatic"
    aks_name                      = "automatic"
    sku_tier                      = "Standard"
    use_aks_preview_cli_extension = true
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
        value = "automatic"
      },
      {
        name  = "enable-hosted-system"
        value = ""
      },
      {
        name  = "zones"
        value = "1 2 3"
      }
    ]
  }
]
