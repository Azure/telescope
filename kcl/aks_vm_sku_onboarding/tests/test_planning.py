import copy
import sys
import unittest
from pathlib import Path
from uuid import UUID


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import planning


SUB = str(UUID(int=1))
NOW = 1000
GATES = ("catalog", "quota", "aks", "permissions", "versions", "architecture",
         "network", "serviceLimits", "inventory", "leases", "history", "systemProfile",
         "peerPlacement")
TARGET = "Standard_E2as_v7"
SYSTEM = "Standard_D4s_v5"
CONTROL = "Standard_D2s_v5"
SECOND = "Standard_DT2s_v5"


def row(name, cpus, family, arch="x64", memory=8, pods=30):
    return {"name": name, "vcpus": cpus, "availableVcpus": cpus,
            "memoryGiB": memory, "architecture": arch, "quotaFamily": family,
            "maxPods": pods, "restrictions": []}


def observation(region):
    catalog = [row(TARGET, 2, "e"), row(SYSTEM, 4, "d"),
               row(CONTROL, 2, "d"), row(SECOND, 2, "dt")]
    return {
        "item": 17, "subscription": SUB, "family": "Easv7", "region": region,
        "observedAt": 990, "expiresAt": 1010,
        "gates": {key: True for key in GATES}, "mixedArchitecture": False,
        "catalog": catalog,
        "eligibility": [{"name": r["name"], "target": True, "system": True, "control": True}
                        for r in catalog],
        "failedSystems": [], "failedControls": [],
        "usage": [{"family": name, "used": 0, "limit": 1000}
                  for name in ("cores", "e", "d", "dt")],
    }


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.claim = {"item": 17, "subscription": SUB, "family": "Easv7",
                      "regions": ["westus3", "eastus2"], "itemCeiling": 100}
        self.policy = {"subscriptions": [SUB], "validRegions": ["westus3", "eastus2"]}
        self.obs = {region: observation(region) for region in self.claim["regions"]}

    def plan(self):
        return planning.plan(self.claim, self.policy, self.obs, NOW)

    def set_limit(self, region, family, limit, used=0):
        for reading in self.obs[region]["usage"]:
            if reading["family"] == family:
                reading.update(limit=limit, used=used)
                return
        self.fail("missing quota fixture")

    def decision(self, region, name, role, value):
        next(x for x in self.obs[region]["eligibility"] if x["name"] == name)[role] = value

    def add_sku(self, region, entry, target=True, system=True, control=True):
        snap = self.obs[region]
        snap["catalog"].append(entry)
        snap["eligibility"].append({"name": entry["name"], "target": target,
                                    "system": system, "control": control})

    def test_paired_peak_deterministic_pure_and_explicitly_unverified(self):
        inputs = copy.deepcopy((self.claim, self.policy, self.obs))
        result = self.plan()
        self.assertEqual((self.claim, self.policy, self.obs), inputs)
        self.assertEqual(result, self.plan())
        self.assertEqual((result["kind"], result["status"], result["mode"], result["rounds"]),
                         ("offline-plan-unverified", "proposal", "paired", 3))
        self.assertEqual((result["region"], result["target"], result["system"], result["control"]),
                         ("westus3", TARGET, SYSTEM, CONTROL))
        readings = result["quota"]["readings"]
        self.assertEqual({key: value["additional"] for key, value in readings.items()},
                         {"e": 100, "d": 124, "cores": 224})
        self.assertEqual(readings["cores"]["headroom"], 1000)
        self.assertEqual(result["pinned"]["quotaFamily"], "e")

    def test_first_pair_across_regions_beats_target_only_in_earlier_region(self):
        self.policy["allowTargetOnly"] = True
        self.set_limit("westus3", "d", 20)
        self.set_limit("westus3", "dt", 0)
        result = self.plan()
        self.assertEqual((result["region"], result["mode"]), ("eastus2", "paired"))
        self.assertTrue(result["rejected"])
        self.assertGreater(result["rejected"][0]["quota"]["readings"]["d"]["deficit"], 0)

    def test_target_only_requires_opt_in_and_all_regions_exhausted(self):
        for region in self.claim["regions"]:
            self.set_limit(region, "d", 12)
            self.set_limit(region, "dt", 0)
        self.assertEqual(self.plan()["status"], "blocked")
        self.policy["allowTargetOnly"] = True
        result = self.plan()
        self.assertEqual((result["region"], result["control"], result["mode"]),
                         ("westus3", None, "target-only"))
        self.assertEqual(result["quota"]["readings"]["d"]["additional"], 12)
        self.assertEqual(result["quota"]["readings"]["cores"]["additional"], 112)

    def test_no_downgrade_on_incomplete_later_region(self):
        self.policy["allowTargetOnly"] = True
        self.set_limit("westus3", "d", 12)
        self.set_limit("westus3", "dt", 0)
        del self.obs["eastus2"]
        with self.assertRaises(ValueError):
            self.plan()

    def test_quota_read_failure_never_turns_into_downgrade(self):
        self.policy["allowTargetOnly"] = True
        self.obs["westus3"]["usage"] = [q for q in self.obs["westus3"]["usage"]
                                        if q["family"] != "d"]
        with self.assertRaises(ValueError):
            self.plan()

    def test_region_order_legacy_and_location_validation(self):
        self.policy["subscriptions"] = {SUB: ["westus3"]}
        with self.assertRaises(ValueError):
            self.plan()
        self.policy["subscriptions"] = {SUB: ["eastus2", "westus3"]}
        self.assertEqual(self.plan()["region"], "westus3")
        self.policy["validRegions"] = ["westus3"]
        with self.assertRaises(ValueError):
            self.plan()
        self.claim["regions"] = ["westus3", "westus3"]
        with self.assertRaises(ValueError):
            self.plan()

    def test_invalid_claim_scope_and_unexpected_fields_block(self):
        for key, value in (("item", True), ("subscription", "bad"), ("itemCeiling", True),
                           ("family", "Eas")):
            with self.subTest(key=key):
                old = self.claim[key]
                self.claim[key] = value
                with self.assertRaises(ValueError):
                    self.plan()
                self.claim[key] = old
        self.obs["westus3"]["retained"] = {"system": SYSTEM}
        with self.assertRaises(ValueError):
            self.plan()

    def test_scope_and_current_gate_fail_closed(self):
        for key, value in (("item", 18), ("subscription", str(UUID(int=2))),
                           ("family", "Eav7"), ("region", "eastus2"),
                           ("observedAt", NOW + 1), ("expiresAt", NOW)):
            with self.subTest(key=key):
                old = self.obs["westus3"][key]
                self.obs["westus3"][key] = value
                with self.assertRaises(ValueError):
                    self.plan()
                self.obs["westus3"][key] = old
        for gate in GATES:
            with self.subTest(gate=gate):
                self.obs["westus3"]["gates"][gate] = False
                with self.assertRaises(ValueError):
                    self.plan()
                self.obs["westus3"]["gates"][gate] = True

    def test_exact_family_and_documented_compatibility_only(self):
        self.add_sku("westus3", row("Standard_E2ads_v7", 2, "other"))
        self.add_sku("westus3", row("Standard_E2as_v6", 2, "other"))
        self.assertEqual(self.plan()["target"], TARGET)
        self.claim["family"] = "Eav7"
        self.obs["westus3"]["family"] = "Eav7"
        self.assertEqual(self.plan()["target"], TARGET)
        self.claim["family"] = "Fadv7"
        self.obs["westus3"]["family"] = "Fadv7"
        self.add_sku("westus3", row("Standard_F2ads_v7", 2, "e"))
        self.add_sku("westus3", row("Standard_F4ads_v7", 4, "e"))
        self.assertEqual(self.plan()["target"], "Standard_F2ads_v7")
        self.claim["family"] = "Fadsv7"
        self.obs["westus3"]["family"] = "Fadsv7"
        self.assertEqual(self.plan()["target"], "Standard_F2ads_v7")

    def test_target_unique_smallest_arch_and_family_must_be_unambiguous(self):
        self.add_sku("westus3", row("Standard_E4as_v7", 4, "e"))
        self.assertEqual(self.plan()["target"], TARGET)
        self.obs["westus3"]["catalog"][-1]["architecture"] = "arm64"
        with self.assertRaises(ValueError):
            self.plan()
        self.obs["westus3"]["catalog"][-1]["architecture"] = "x64"
        self.obs["westus3"]["catalog"][-1]["quotaFamily"] = "other"
        with self.assertRaises(ValueError):
            self.plan()
        self.obs["westus3"]["catalog"][-1]["quotaFamily"] = "e"
        self.obs["westus3"]["catalog"][-1]["vcpus"] = 2
        self.obs["westus3"]["catalog"][-1]["availableVcpus"] = 2
        with self.assertRaises(ValueError):
            self.plan()

    def test_approved_target_and_ordered_role_restrictions(self):
        self.add_sku("westus3", row("Standard_E4as_v7", 4, "e"))
        self.policy["targets"] = {"Easv7": [TARGET, "e"]}
        self.policy["controls"] = [SECOND, CONTROL]
        self.policy["systems"] = [SYSTEM]
        self.assertEqual(self.plan()["control"], SECOND)
        self.policy["targets"]["Easv7"][1] = "wrong"
        self.obs["eastus2"]["catalog"] = []
        self.obs["eastus2"]["eligibility"] = []
        self.assertEqual(self.plan()["status"], "blocked")
        self.policy["targets"] = None
        with self.assertRaises(ValueError):
            self.plan()

    def test_control_must_be_distinct_d_dt_cpu_arch_and_eligible(self):
        self.policy["controls"] = [TARGET, SECOND, CONTROL]
        self.decision("westus3", SECOND, "control", False)
        self.assertEqual(self.plan()["control"], CONTROL)
        self.obs["westus3"]["catalog"][2]["architecture"] = "arm64"
        self.assertEqual(self.plan()["region"], "eastus2")
        self.obs["westus3"]["catalog"][2]["architecture"] = "x64"
        self.obs["westus3"]["catalog"][2]["vcpus"] = 4
        self.obs["westus3"]["catalog"][2]["availableVcpus"] = 4
        self.assertEqual(self.plan()["region"], "eastus2")

    def test_independent_role_evidence_and_scoped_failed_lists(self):
        self.decision("westus3", CONTROL, "control", False)
        self.assertEqual(self.plan()["control"], SECOND)
        self.obs["westus3"]["failedControls"] = [{"name": SECOND, "disposition": "pure-capacity"}]
        self.assertEqual(self.plan()["region"], "eastus2")
        self.obs["westus3"]["failedControls"] = []
        self.obs["westus3"]["failedSystems"] = [{"name": SYSTEM, "disposition": "pure-capacity"}]
        self.assertEqual(self.plan()["region"], "eastus2")
        del self.obs["westus3"]["eligibility"][0]["target"]
        with self.assertRaises(ValueError):
            self.plan()

    def test_quota_failure_cannot_be_excluded_or_downgraded(self):
        self.policy["allowTargetOnly"] = True
        self.obs["westus3"]["failedControls"] = [{"name": CONTROL, "disposition": "quota"}]
        with self.assertRaises(ValueError):
            self.plan()
        self.obs["westus3"]["failedControls"] = [CONTROL]
        with self.assertRaises(ValueError):
            self.plan()

    def test_system_requirements_restrictions_and_mixed_architecture(self):
        sysrow = self.obs["westus3"]["catalog"][1]
        for key, invalid in (("memoryGiB", 3), ("maxPods", 29),
                             ("availableVcpus", 2), ("restrictions", ["NotAvailable"])):
            with self.subTest(key=key):
                old = sysrow[key]
                sysrow[key] = invalid
                try:
                    self.assertEqual(self.plan()["region"], "eastus2")
                finally:
                    sysrow[key] = old
        sysrow["vcpus"] = sysrow["availableVcpus"] = 2
        self.assertEqual(self.plan()["region"], "eastus2")
        sysrow["vcpus"] = sysrow["availableVcpus"] = 4
        sysrow["architecture"] = "arm64"
        self.assertEqual(self.plan()["region"], "eastus2")
        self.obs["westus3"]["mixedArchitecture"] = True
        self.assertEqual(self.plan()["region"], "westus3")

    def test_no_b_system_even_if_evidence_says_yes(self):
        self.add_sku("westus3", row("Standard_B4s_v5", 4, "d"))
        self.policy["systems"] = ["Standard_B4s_v5"]
        self.assertEqual(self.plan()["status"], "blocked")

    def test_ceiling_and_shared_family_quotas(self):
        self.claim["itemCeiling"] = 99
        with self.assertRaises(ValueError):
            self.plan()
        self.claim["itemCeiling"] = 100
        self.set_limit("westus3", "d", 123)
        result = self.plan()
        self.assertEqual(result["control"], SECOND)
        self.assertEqual(result["rejected"][0]["quota"]["readings"]["d"]["deficit"], 1)

    def test_all_arms_share_bucket_and_usage_is_accounted_once(self):
        snap = self.obs["westus3"]
        for item in snap["catalog"]:
            item["quotaFamily"] = "d"
        self.set_limit("westus3", "d", 300, used=50)
        self.set_limit("westus3", "cores", 300, used=50)
        readings = self.plan()["quota"]["readings"]
        self.assertEqual(readings["d"]["additional"], 224)
        self.assertEqual(readings["cores"]["additional"], 224)
        self.assertEqual(readings["d"]["headroom"], 250)
        self.assertEqual(readings["d"]["deficit"], 0)

    def test_unknown_second_control_quota_does_not_allow_target_only(self):
        self.policy["allowTargetOnly"] = True
        self.set_limit("westus3", "d", 12)
        self.obs["westus3"]["usage"] = [q for q in self.obs["westus3"]["usage"]
                                        if q["family"] != "dt"]
        with self.assertRaises(ValueError):
            self.plan()

    def test_ambiguity_missing_or_inconsistent_quota_blocks(self):
        cases = [
            lambda s: s["usage"].append(copy.deepcopy(s["usage"][0])),
            lambda s: s["usage"].pop(0),
            lambda s: s["usage"][0].update(used=1, limit=0),
            lambda s: s["usage"][1].update(used=1),
            lambda s: s["catalog"].append(copy.deepcopy(s["catalog"][0])),
            lambda s: s["eligibility"].pop(),
        ]
        for change in cases:
            with self.subTest(change=change):
                saved = copy.deepcopy(self.obs["westus3"])
                change(self.obs["westus3"])
                with self.assertRaises(ValueError):
                    self.plan()
                self.obs["westus3"] = saved

    def test_failure_is_not_treated_as_empty_or_success(self):
        for key, value in (("catalog", None), ("usage", None), ("failedSystems", None),
                           ("mixedArchitecture", None), ("eligibility", None)):
            with self.subTest(key=key):
                old = self.obs["westus3"][key]
                self.obs["westus3"][key] = value
                with self.assertRaises(ValueError):
                    self.plan()
                self.obs["westus3"][key] = old


if __name__ == "__main__":
    unittest.main()
