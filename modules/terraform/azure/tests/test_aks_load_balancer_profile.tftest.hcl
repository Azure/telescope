mock_provider "azurerm" {}
mock_provider "azapi" {}
mock_provider "local" {}
mock_provider "random" {}

variables {
  scenario_type  = "perf-eval"
  scenario_name  = "csi-autoscale-5k"
  deletion_delay = "2h"
  owner          = "storage"
  json_input = {
    run_id = "123456789"
    region = "australiaeast"
  }
  aks_config_list = [
    {
      role       = "cas"
      aks_name   = "test-aks"
      dns_prefix = "testaks"
      sku_tier   = "Standard"
      network_profile = {
        network_plugin      = "azure"
        network_plugin_mode = "overlay"
        load_balancer_profile = {
          managed_outbound_ip_count = 32
          outbound_ports_allocated  = 256
        }
      }
      default_node_pool = {
        name                         = "system"
        node_count                   = 5
        vm_size                      = "Standard_D8ds_v5"
        only_critical_addons_enabled = true
        temporary_name_for_rotation  = "systemtmp"
      }
      extra_node_pool = []
    }
  ]
}

run "passes_outbound_sizing_through_both_modules" {
  command = plan

  assert {
    condition     = module.aks["cas"].aks_cluster.network_profile[0].load_balancer_profile[0].managed_outbound_ip_count == 32
    error_message = "The cluster must receive all 32 managed outbound IPs."
  }

  assert {
    condition     = module.aks["cas"].aks_cluster.network_profile[0].load_balancer_profile[0].outbound_ports_allocated == 256
    error_message = "The cluster must reserve 256 SNAT ports per node."
  }

  assert {
    condition     = module.aks["cas"].aks_cluster.network_profile[0].outbound_type == null
    error_message = "Explicit sizing must not override the existing outbound-type default."
  }
}

run "preserves_omitted_profile" {
  command = plan

  variables {
    aks_config_list = [
      merge(var.aks_config_list[0], {
        network_profile = {
          network_plugin      = "azure"
          network_plugin_mode = "overlay"
        }
      })
    ]
  }

  assert {
    condition     = var.aks_config_list[0].network_profile.load_balancer_profile == null
    error_message = "Existing scenarios must not opt into an outbound profile by default."
  }

  assert {
    condition     = module.aks["cas"].aks_cluster.network_profile[0].outbound_type == null
    error_message = "Existing scenarios must retain their unset outbound type."
  }
}
