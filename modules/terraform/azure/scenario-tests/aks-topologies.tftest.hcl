mock_provider "azurerm" {
  source = "./tests"
}
mock_provider "azapi" {}

variables {
  scenario_type  = "perf-eval"
  scenario_name  = "synthetic-aks"
  deletion_delay = "2h"
  owner          = "aks"
  json_input = {
    run_id = "123456789"
    region = "eastus2"
  }
  aks_config_list = [{
    role       = "minimal"
    aks_name   = "minimal"
    dns_prefix = "minimal"
    sku_tier   = "Standard"
    network_profile = {
      network_plugin      = "azure"
      network_plugin_mode = "overlay"
    }
    default_node_pool = {
      name                         = "default"
      node_count                   = 1
      vm_size                      = "Standard_D2s_v3"
      only_critical_addons_enabled = false
      temporary_name_for_rotation  = "defaulttmp"
    }
    extra_node_pool = []
  }]
}

run "minimal_aks_without_extra_pools" {
  command = plan

  assert {
    condition = (
      module.aks["minimal"].aks_cluster.default_node_pool[0].node_count == 1 &&
      length(module.aks["minimal"].aks_cluster_nood_pools) == 0
    )
    error_message = "Minimal AKS must plan only its single-node default pool."
  }
}

run "multiple_aks_clusters_without_acr" {
  command = plan

  variables {
    aks_config_list = [
      for role in ["client", "server"] : merge(var.aks_config_list[0], {
        role       = role
        aks_name   = "aks-${role}"
        dns_prefix = role
      })
    ]
  }

  assert {
    condition = (
      length(module.aks) == 2 &&
      alltrue([for cluster in var.aks_config_list : module.aks[cluster.role].aks_cluster.name == cluster.aks_name])
    )
    error_message = "Each role must plan its own AKS cluster."
  }

  assert {
    condition     = length(azurerm_role_assignment.workload_acr_pull) == 0
    error_message = "Clusters without a workload registry must not require ACR pull assignments."
  }
}
