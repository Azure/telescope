mock_provider "azurerm" {
  source = "./tests"
}
mock_provider "azapi" {}

run "cas_preserves_extra_node_pool_counts" {
  command = plan

  assert {
    condition = alltrue([
      for cluster in var.aks_config_list : alltrue([
        for pool in cluster.extra_node_pool :
        module.aks[cluster.role].aks_cluster_nood_pools[pool.name].node_count == pool.node_count
      ])
    ])
    error_message = "The CAS plan must preserve each extra node pool's configured node count, including zero."
  }
}
