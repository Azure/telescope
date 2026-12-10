scenario_type  = "perf-eval"
scenario_name  = "stls-bootstrap-cri"
deletion_delay = "2h"
owner          = "aks"

network_config_list = [
  {
    role               = "client"
    vnet_name          = "stls-cri-vnet"
    vnet_address_space = "10.0.0.0/9"
    subnet = [
      {
        name           = "stls-cri-subnet-1"
        address_prefix = "10.0.0.0/16"
      }
    ]
    network_security_group_name = ""
    nic_public_ip_associations  = []
    nsr_rules                   = []
  }
]

aks_cli_config_list = [
  {
    role     = "client"
    aks_name = "stls-cri-win"
    aks_custom_headers = [
      "AKSHTTPCustomFeatures=Microsoft.ContainerService/EnableSecureTLSBootstrapping"
    ]
    sku_tier = "Standard"
    subnet_name = "stls-cri-vnet"
    optional_parameters = [
      {
        name = "dns-name-prefix"
        value = "stls-cri-win"
      },
      {
        name = "network-plugin"
        value = "azure"
      },
      {
        name = "network-plugin-mode"
        value = "overlay"
      },
      {
        name = "pod-cidr"
        value = "10.0.0.0/9"
      },
      {
        name = "service-cidr"
        value = "192.168.0.0/16"
      },
      {
        name = "dns-service-ip"
        value = "192.168.0.10"
      },
      {
        name = "node-osdisk-type"
        value = "Managed"
      },
      {
        name = "nodepool-taints"
        value = "CriticalAddonsOnly=true:NoSchedule"
      }
    ]
    default_node_pool = {
      name       = "default"
      node_count = 3
      vm_size    = "Standard_D16_v5"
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
        name       = "prompool"
        node_count = 1
        vm_size    = "Standard_D16_v5"
        optional_parameters = [
          {
            name = "labels"
            value = "prometheus=true"
          }
        ]
      },
      {
        name       = "user"
        node_count = 10
        vm_size    = "Standard_D16ds_v5"
        optional_parameters = [
          {
            name = "labels"
            value = "cri-resource-consume=true"
          },
          {
            name = "node-taints"
            value = "cri-resource-consume=true:NoSchedule"
          },
          {
            name = "node-osdisk-type"
            value = "Ephemeral"
          },
          {
            name = "os-type"
            value = "Windows"
          },
          {
            name = "os-sku"
            value = "Windows2022"
          }
        ]
      }
    ]
    kubernetes_version = "1.32"
  }
]