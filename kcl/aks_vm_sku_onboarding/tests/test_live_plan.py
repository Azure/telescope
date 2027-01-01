import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import board
import live_plan


SUB = board.ONBOARDING_SUBSCRIPTION
TENANT = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
TARGET = "Standard_E2as_v7"
SYSTEM = "Standard_D4s_v5"
CONTROL = "Standard_D2s_v5"
REGIONS = ["westus3", "eastus2"]


def vm(name, cpus, bucket, arch="x64"):
    caps = dict(vCPUs=str(cpus), vCPUsAvailable=str(cpus), MemoryGB="8",
                CpuArchitectureType=arch)
    return dict(name=name, family=bucket, resourceType="virtualMachines",
                locations=REGIONS, restrictions=[],
                capabilities=[dict(name=k, value=v) for k, v in caps.items()])


def usage(key, limit):
    return dict(name=dict(value=key), currentValue=0, limit=limit)


class LivePlanTests(unittest.TestCase):
    def setUp(self):
        raw = dict(subscription=SUB, regions=REGIONS, skuFamilies=["Eav7", "Fadv7"],
                   maxAvailableQuota=100, dependencyDueDate="2030-01-01")
        self.request, _ = board.parse_test_block(board.MARKER + json.dumps(raw))
        self.policy = dict(tenant=TENANT,
                           controls=[CONTROL], systems=[SYSTEM],
                           version="1.34.2", unrelated=True)
        self.account = dict(id=SUB, tenantId=TENANT, state="Enabled")
        self.versions = dict(values=[dict(version="1.34", isPreview=False,
                                          patchVersions={"1.34.2": {}})])
        self.catalog = [vm(TARGET, 2, "E"), vm(SYSTEM, 4, "d"), vm(CONTROL, 2, "D")]
        self.usage = [usage("cores", 224), usage("e", 100), usage("d", 124)]
        self.locations = dict(value=[dict(name=r) for r in REGIONS])
        self.reads = {("account", "show"): self.account,
                      ("rest", "--method", "get", "--url",
                       f"https://management.azure.com/subscriptions/{SUB}/locations?api-version=2022-12-01"):
                          self.locations}
        for region in REGIONS:
            self.reads["aks", "get-versions", "--location", region] = self.versions
            self.reads["vm", "list-skus", "--location", region, "--all",
                       "--resource-type", "virtualMachines"] = self.catalog
            self.reads["vm", "list-usage", "--location", region] = self.usage
        self.az = Mock(side_effect=lambda *args: self.reads[args])

    def select(self, family="Eav7"):
        return live_plan.select(self.az, self.request, family, self.policy)

    def test_cli_location_case_and_string_usage(self):
        for row in self.catalog:
            row["locations"] = ["WestUS3"]
        for row in self.usage:
            row.update(currentValue="0", limit=str(row["limit"]))
        self.assertEqual(self.select()["region"], "westus3")
        for bad in ("-1", "0.1", True, None):
            self.usage[0]["currentValue"] = bad
            self.assertRaises(ValueError, self.select)

    def test_order_and_smallest_matching_catalog_size(self):
        self.catalog.insert(0, vm("Standard_E4as_v7", 4, "e"))
        plan = self.select()
        self.assertEqual([plan[k] for k in ("region", "target", "system", "control", "arch")],
                         [REGIONS[0], TARGET, SYSTEM, CONTROL, "x64"])
        self.assertFalse(any(REGIONS[1] in c.args for c in self.az.call_args_list))

    def test_exact_exception(self):
        self.assertRaises(ValueError, self.select, "Fadv7")
        self.catalog.extend(vm(n, 2, "e") for n in ("Standard_F2ad_v7", "Standard_F2ads_v7"))
        self.assertEqual(self.select("fADV7")["target"], "Standard_F2ads_v7")

    def test_subscription_must_match_before_azure_reads(self):
        self.request["subscription"] = TENANT
        self.assertRaises(ValueError, self.select)
        self.az.assert_not_called()

    def test_identity_and_location(self):
        for key, value in (("id", TENANT), ("tenantId", SUB), ("state", "Disabled")):
            original = self.account[key]
            self.account[key] = value
            self.assertRaises(ValueError, self.select)
            self.account[key] = original
        self.locations["value"].pop()
        self.assertRaises(ValueError, self.select)

    def test_incomplete_location_response_blocks_selection(self):
        self.locations["nextLink"] = "more"
        self.assertRaises(ValueError, self.select)
        self.locations.clear()
        self.assertRaises(ValueError, self.select)

    def test_patch_and_preview(self):
        self.versions["values"][0]["isPreview"] = True
        self.assertRaises(ValueError, self.select)
        self.versions["values"][0]["isPreview"] = False
        self.policy["version"] = "1.34.20"
        self.assertRaises(ValueError, self.select)

    def test_ordered_deficit_fallback(self):
        self.reads["vm", "list-usage", "--location", REGIONS[0]] = [
            usage("cores", 224), usage("e", 100), usage("d", 123)]
        self.assertEqual(self.select()["region"], REGIONS[1])

    def test_ambiguous_or_missing_reading_blocks_fallback(self):
        self.usage.append(usage("D", 124))
        self.assertRaises(ValueError, self.select)
        self.usage.pop()
        self.usage.pop()
        self.assertRaises(ValueError, self.select)

    def test_item_ceiling_and_system_peak(self):
        plan = self.select()
        self.assertEqual(plan["maxCores"], 224)
        self.request["maxAvailableQuota"] = 99
        self.assertRaises(ValueError, self.select)
        self.request["maxAvailableQuota"] = 125
        self.assertEqual(self.select()["maxCores"], 274)
        self.assertRaises(ValueError, live_plan.recheck, self.az, self.request, plan)

    def test_larger_system_pool_and_regional_shortfall(self):
        self.catalog[1] = vm("Standard_D8s_v5", 8, "d")
        self.policy["systems"] = ["Standard_D8s_v5"]
        self.usage[-1]["limit"] = 148
        self.usage[0]["limit"] = 248
        self.assertEqual(self.select()["maxCores"], 248)
        self.usage[0]["limit"] = 247
        self.assertRaises(ValueError, self.select)

    def test_no_target_only_or_inexact_control(self):
        for name, count, arch in (("Standard_DX2s_v5", 2, "x64"),
                                  ("Standard_D8s_v5", 8, "x64"), (CONTROL, 2, "Arm64")):
            self.policy["controls"] = [name]
            self.catalog[-1] = vm(name, count, "d", arch)
            self.assertRaises(ValueError, self.select)
        self.catalog[-1] = vm(CONTROL, 2, "d")
        self.catalog[-1]["restrictions"] = [{"type": "Location"}]
        self.assertRaises(ValueError, self.select)

    def test_unusable_system_and_constrained_target(self):
        self.catalog[1] = vm(SYSTEM, 2, "d")
        self.assertRaises(ValueError, self.select)
        self.catalog[1] = vm(SYSTEM, 4, "d")
        self.catalog[0]["capabilities"][1]["value"] = "1"
        self.assertRaises(ValueError, self.select)

    def test_control_fallback_with_separate_bucket(self):
        dt = "Standard_DT2s_v5"
        self.policy["controls"].append(dt)
        self.catalog.append(vm(dt, 2, "dt"))
        self.usage[-1]["limit"] = 24
        self.usage.append(usage("dt", 100))
        self.assertEqual(self.select()["control"], dt)

    def test_control_cannot_be_target(self):
        self.request["skuFamilies"] = ["Dsv5"]
        self.usage[-1]["limit"] = 224
        self.assertRaises(ValueError, self.select, "Dsv5")

    def test_arm_and_dt(self):
        dt = "Standard_DT2s_v5"
        self.policy["controls"] = [dt]
        self.catalog[:] = [vm(TARGET, 2, "e", "Arm64"), vm(SYSTEM, 4, "d", "Arm64"),
                           vm(dt, 2, "d", "Arm64")]
        self.assertEqual(self.select()["arch"], "arm64")

    def test_recheck_pins_region_and_reloads_shared_quota(self):
        plan = self.select()
        self.assertTrue(live_plan.recheck(self.az, self.request, plan))
        self.usage[-1]["currentValue"] = 1
        self.assertRaises(ValueError, live_plan.recheck, self.az, self.request, plan)
        self.usage[-1]["currentValue"] = 0
        self.usage[0]["limit"] = 223
        self.assertRaises(ValueError, live_plan.recheck, self.az, self.request, plan)
        self.assertFalse(any(REGIONS[1] in c.args for c in self.az.call_args_list))

    def test_recheck_rejects_catalog_drift(self):
        plan = self.select()
        self.catalog[0]["family"] = "other"
        self.usage.append(usage("other", 100))
        self.assertRaises(ValueError, live_plan.recheck, self.az, self.request, plan)
