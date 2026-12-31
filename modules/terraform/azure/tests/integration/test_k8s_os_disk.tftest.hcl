mock_provider "azurerm" {
  source = "./tests"
}
mock_provider "azapi" {}

run "json_machine_type_overrides_disk_benchmark_pools" {
  command = plan

  assert {
    condition = (
      var.json_input.k8s_machine_type != var.aks_config_list[0].default_node_pool.vm_size &&
      var.json_input.k8s_machine_type != var.aks_config_list[0].extra_node_pool[0].vm_size
    )
    error_message = "The disk benchmark must supply a distinct JSON machine type to exercise override precedence."
  }

  assert {
    condition = (
      module.aks["storage"].aks_cluster.default_node_pool[0].vm_size == var.json_input.k8s_machine_type &&
      module.aks["storage"].aks_cluster_nood_pools["user"].vm_size == var.json_input.k8s_machine_type
    )
    error_message = "The JSON machine type must override both default and user pool VM sizes."
  }
}
