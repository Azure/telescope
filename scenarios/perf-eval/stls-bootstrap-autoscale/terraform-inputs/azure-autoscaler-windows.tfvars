scenario_type  = "perf-eval"
scenario_name  = "stls-bootstrap-autoscale"
deletion_delay = "2h"
owner          = "aks"

aks_cli_config_list = [
  {
    role     = "cas"
    aks_name = "stls-autoscaler-win"
    sku_tier = "Standard"
    aks_custom_headers = [
      "AKSHTTPCustomFeatures=Microsoft.ContainerService/EnableSecureTLSBootstrapping"
    ]
    subnet_name = "stls-autoscaler-win-subnet"
    kubernetes_version = "1.33"
    optional_parameters = [
      {
        name  = "dns-name-prefix"
        value = "stls-autoscaler-win"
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
        value = "10.128.0.0/11"
      },
      {
        name  = "node-osdisk-type"
        value = "Managed"
      },
      {
        name  = "cluster-autoscaler-profile"
        value = "scan-interval=20s,scale-down-delay-after-add=1m,scale-down-delay-after-failure=1m,scale-down-unneeded-time=1m,scale-down-unready-time=5m,max-graceful-termination-sec=30,max-empty-bulk-delete=1000,skip-nodes-with-local-storage=false,max-total-unready-percentage=90"
      }
    ]
    default_node_pool = {
      name       = "system"
      node_count = 5
      vm_size    = "Standard_D4_v5"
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
        name       = "user1"
        node_count = 1
        vm_size    = "Standard_D2ds_v4"
        optional_parameters = [
          {
            name  = "enable-cluster-autoscaler"
            value = ""
          },
          {
            name  = "min-count"
            value = "1"
          },
          {
            name  = "max-count"
            value = "251"
          },
          {
            name  = "max-pods"
            value = "110"
          },
          {
            name  = "labels"
            value = "cas=dedicated"
          },
          {
            name  = "os-type"
            value = "Windows"
          }
        ]
      },
      {
        name       = "user2"
        node_count = 0
        vm_size    = "Standard_D2ds_v4"
        optional_parameters = [
          {
            name  = "enable-cluster-autoscaler"
            value = ""
          },
          {
            name  = "min-count"
            value = "0"
          },
          {
            name  = "max-count"
            value = "250"
          },
          {
            name  = "max-pods"
            value = "110"
          },
          {
            name  = "labels"
            value = "cas=dedicated"
          },
          {
            name  = "os-type"
            value = "Windows"
          }
        ]
      },
      {
        name       = "user3"
        node_count = 0
        vm_size    = "Standard_D2ds_v4"
        optional_parameters = [
          {
            name  = "enable-cluster-autoscaler"
            value = ""
          },
          {
            name  = "min-count"
            value = "0"
          },
          {
            name  = "max-count"
            value = "250"
          },
          {
            name  = "max-pods"
            value = "110"
          },
          {
            name  = "labels"
            value = "cas=dedicated"
          },
          {
            name  = "os-type"
            value = "Windows"
          }
        ]
      },
      {
        name       = "user4"
        node_count = 0
        vm_size    = "Standard_D2ds_v4"
        optional_parameters = [
          {
            name  = "enable-cluster-autoscaler"
            value = ""
          },
          {
            name  = "min-count"
            value = "0"
          },
          {
            name  = "max-count"
            value = "250"
          },
          {
            name  = "max-pods"
            value = "110"
          },
          {
            name  = "labels"
            value = "cas=dedicated"
          },
          {
            name  = "os-type"
            value = "Windows"
          }
        ]
      }
    ]
  }
]
