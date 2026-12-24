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
}

run "minimal_aks_without_extra_pools" {
  command = plan

  variables {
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

  assert {
    condition = (
      module.aks["minimal"].aks_cluster.default_node_pool[0].node_count == 1 &&
      length(module.aks["minimal"].aks_cluster_nood_pools) == 0
    )
    error_message = "Minimal AKS must plan only its single-node default pool."
  }
}
