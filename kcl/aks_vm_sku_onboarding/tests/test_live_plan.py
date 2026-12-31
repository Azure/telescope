import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import board
import live_plan


SUB = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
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
        self.policy = dict(subscriptions={SUB: REGIONS[::-1]}, tenant=TENANT,
                           targets=[TARGET], controls=[CONTROL], systems=[SYSTEM],
                           version="1.34.2", maxCores=224, unrelated=True)
        self.account = dict(id=SUB, tenantId=TENANT, state="Enabled")
        self.versions = dict(values=[dict(version="1.34", isPreview=False,
                                          patchVersions={"1.34.2": {}})])
        self.catalog = [vm(TARGET, 2, "E"), vm(SYSTEM, 4, "d"), vm(CONTROL, 2, "D")]
        self.usage = [usage("cores", 224), usage("e", 100), usage("d", 124)]
        self.reads = {("account", "show"): self.account,
                      ("account", "list-locations"): [dict(name=r) for r in REGIONS]}
        for region in REGIONS:
            self.reads["aks", "get-versions", "--location", region] = self.versions
            self.reads["vm", "list-skus", "--location", region, "--all",
                       "--resource-type", "virtualMachines"] = self.catalog
            self.reads["vm", "list-usage", "--location", region] = self.usage
        self.az = Mock(side_effect=lambda *args: self.reads[args])

    def select(self, family="Eav7"):
        return live_plan.select(self.az, self.request, family, self.policy)

    def test_order_and_smallest_approved(self):
        self.policy["targets"].insert(0, "Standard_E4as_v7")
        self.catalog.insert(0, vm("Standard_E4as_v7", 4, "e"))
        plan = self.select()
        self.assertEqual([plan[k] for k in ("region", "target", "system", "control", "arch")],
                         [REGIONS[0], TARGET, SYSTEM, CONTROL, "x64"])
        self.assertFalse(any(REGIONS[1] in c.args for c in self.az.call_args_list))

    def test_exact_exception(self):
        self.assertRaises(ValueError, self.select, "Fadv7")
        self.policy["targets"] = ["Standard_F2ad_v7", "Standard_F2ads_v7"]
        self.catalog.extend(vm(n, 2, "e") for n in self.policy["targets"])
        self.assertEqual(self.select("fADV7")["target"], "Standard_F2ads_v7")

    def test_all_regions_must_be_authorized(self):
        self.policy["subscriptions"][SUB] = REGIONS[:1]
        self.assertRaises(ValueError, self.select)
        self.az.assert_not_called()

    def test_identity_and_location(self):
        for key, value in (("id", TENANT), ("tenantId", SUB), ("state", "Disabled")):
            original = self.account[key]
            self.account[key] = value
            self.assertRaises(ValueError, self.select)
            self.account[key] = original
        self.reads["account", "list-locations"].pop()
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

    def test_caps(self):
        self.policy["maxCores"] = 223
        self.assertRaises(ValueError, self.select)
        self.policy["maxCores"] = 224
        self.request["maxAvailableQuota"] = 99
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
        self.policy["targets"] = [CONTROL]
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
