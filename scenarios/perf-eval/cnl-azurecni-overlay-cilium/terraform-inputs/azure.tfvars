scenario_type  = "perf-eval"
scenario_name  = "cnl-azurecni-overlay-cilium"
deletion_delay = "20h"
owner          = "aks"

aks_cli_config_list = [
  {
    role                          = "slo"
    aks_name                      = "telescope-acns-scale-test"
    sku_tier                      = "Standard"
    use_aks_preview_cli_extension = true

    optional_parameters = [
      {
        name  = "generate-ssh-keys"
        value = ""
      },
      {
        name  = "max-pods"
        value = "250"
      },
      {
        name  = "network-plugin"
        value = "azure"
      },
      {
        name  = "network-plugin-mode"
        value = "overlay"
      },
      {
        name  = "pod-cidr"
        value = "100.64.0.0/10"
      },
      {
        name  = "enable-acns"
        value = ""
      },
      {
        name  = "enable-container-network-logs"
        value = ""
      },
      {
        name  = "enable-addons"
        value = "monitoring"
      },
      {
        name  = "enable-high-log-scale-mode"
        value = ""
      },
      {
        name  = "network-dataplane"
        value = "cilium"
      },
      {
        name  = "load-balancer-managed-outbound-ip-count"
        value = "20"
      }
    ]

    default_node_pool = {
      name                 = "default"
      node_count           = 5
      auto_scaling_enabled = false
      vm_size              = "Standard_D4s_v5"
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
        name                 = "prompool"
        node_count           = 1
        auto_scaling_enabled = false
        vm_size              = "Standard_D32s_v5"
        optional_parameters = [
          {
            name  = "labels"
            value = "prometheus=true"
          }
        ]
      },
      {
        name                 = "traffic"
        node_count           = 1000
        auto_scaling_enabled = false
        max_pods             = 250
        vm_size              = "Standard_D4s_v5"
        optional_parameters = [
          {
            name  = "labels"
            value = "slo=true scale-test=true"
          }
        ]
      }
    ]
  }
]
