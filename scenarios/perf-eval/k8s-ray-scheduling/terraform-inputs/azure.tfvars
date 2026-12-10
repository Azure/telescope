scenario_type  = "perf-eval"
scenario_name  = "k8s-ray-scheduling"
deletion_delay = "4h"
owner          = "aks"

aks_cli_config_list = [
  {
    role                          = "client"
    aks_name                      = "ray-scheduling"
    sku_tier                      = "Standard"
    use_aks_preview_private_build = false
    use_custom_configurations     = false
    default_node_pool = {
      name       = "default"
      node_count = 2
      vm_size    = "Standard_D64ds_v6"
    }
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
      },
      {
        name       = "kwokpool"
        node_count = 1
        vm_size    = "Standard_D64ds_v6"
        optional_parameters = [
          {
            name  = "labels"
            value = "kwok=true"
          },
          {
            name  = "node-taints"
            value = "kwok=true:NoSchedule"
          },
        ]
      },
    ]
    optional_parameters = [
      {
        name  = "network-plugin"
        value = "azure"
      },
      {
        name  = "network-plugin-mode"
        value = "overlay"
      },
      {
        name  = "nodepool-labels"
        value = "default=true"
      }
    ]
  }
]

