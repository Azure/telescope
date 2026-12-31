mock_provider "azurerm" {
  source = "./tests"
}
mock_provider "azapi" {}

run "ccp_provisioning_requests_h2_control_plane" {
  command = plan

  assert {
    condition     = module.azapi["ccp-provisioning-H2"].resource_body.properties.controlPlaneScalingProfile.scalingSize == "H2"
    error_message = "The CCP azure-H2 benchmark must request H2 control plane scaling in the AzAPI body."
  }
}
