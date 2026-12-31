import dataclasses
import socket
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import report


SUCCESS = (report.Status.SUCCESS,) * 5
UNKNOWN = (report.Status.UNKNOWN,) * 5
PAIR = report.Pair(report.Status.SUCCESS, 14400, SUCCESS, SUCCESS, report.Cleanup.UNKNOWN)
FAMILY = report.Family("Dav7", "westus3", "Standard_D2a_v7", "Standard_D4s_v5",
                       "Standard_D2s_v5", (PAIR,))
REPORT = report.Report(17, 100, "2026-12-31",
                       "https://dev.azure.com/org/project/_build/results?buildId=100", (FAMILY,))


class ReportTests(unittest.TestCase):
    def test_exact_reviewable_html(self):
        self.assertEqual(report.prepare_comment(REPORT), (
            "<p>AKS SKU daily result — evidence and cleanup are unverified; "
            "caller-reported outcomes are not qualification.</p>"
            '<p>Item: 17; run: 100; date: 2026-12-31; pipeline: '
            '<a href="https://dev.azure.com/org/project/_build/results?buildId=100">'
            "https://dev.azure.com/org/project/_build/results?buildId=100</a></p>"
            "<p>aks-sku-daily:17:run:100</p>"
            "<p>Family: Dav7; region: westus3; target: Standard_D2a_v7; "
            "system: Standard_D4s_v5; control: Standard_D2s_v5</p>"
            "<p>Pair 1: reported success; elapsed: 14400 seconds; 4-hour limit: not exceeded; "
            "cleanup: unknown (unverified).</p><ul>"
            "<li>Scale 0 to 1: target reported success; control reported success</li>"
            "<li>Single pod Ready: target reported success; control reported success</li>"
            "<li>Scale 1 to 50: target reported success; control reported success</li>"
            "<li>49 new pods Ready: target reported success; control reported success</li>"
            "<li>Scale 50 to 0: target reported success; control reported success</li>"
            "</ul><p>Pair 2: not supplied (unrun or unknown).</p>"
            "<p>Pair 3: not supplied (unrun or unknown).</p>"
        ))

    def test_multiple_families_three_pairs_and_failure_states(self):
        phases = (report.Status.FAILED, report.Status.TIMEOUT, report.Status.INCOMPLETE,
                  report.Status.NOT_RUN, report.Status.UNKNOWN)
        failed = report.Pair(report.Status.FAILED, 14401, phases, UNKNOWN, report.Cleanup.FAILED)
        unknown = report.Pair(report.Status.UNKNOWN, None, UNKNOWN, UNKNOWN, report.Cleanup.NOT_RUN)
        family = dataclasses.replace(FAMILY, pairs=(PAIR, failed, unknown))
        second = dataclasses.replace(FAMILY, family="Dadsv7", pairs=())
        text = report.prepare_comment(dataclasses.replace(REPORT, families=(family, second)))
        self.assertEqual(text.count("aks-sku-daily:"), 1)
        self.assertEqual(text.count("<li>"), 15)
        self.assertIn("Pair 2: failed; elapsed: 14401 seconds; 4-hour limit: exceeded; cleanup: failed", text)
        self.assertIn("Pair 3: unknown; elapsed: unknown; 4-hour limit: unknown; cleanup: not run", text)
        for value in ("failed", "timeout", "incomplete", "not run", "unknown"):
            self.assertIn("target " + value, text)
        self.assertIn("Family: Dadsv7", text)
        self.assertEqual(text.count("not supplied (unrun or unknown)"), 3)
        self.assertNotIn("passed", text.lower())

    def test_missing_evidence_cannot_be_reported_as_success(self):
        variants = [
            dataclasses.replace(PAIR, elapsed_seconds=None),
            dataclasses.replace(PAIR, elapsed_seconds=14401),
            dataclasses.replace(PAIR, target_phases=(report.Status.NOT_RUN,) + SUCCESS[1:]),
            dataclasses.replace(PAIR, control_phases=(report.Status.UNKNOWN,) + SUCCESS[1:]),
        ]
        for pair in variants:
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                report.prepare_comment(dataclasses.replace(REPORT, families=(dataclasses.replace(FAMILY, pairs=(pair,)),)))
        for status in (report.Status.NOT_RUN, report.Status.INCOMPLETE, report.Status.UNKNOWN):
            pair = report.Pair(status, None, UNKNOWN, UNKNOWN, report.Cleanup.UNKNOWN)
            text = report.prepare_comment(dataclasses.replace(
                REPORT, families=(dataclasses.replace(FAMILY, pairs=(pair,)),)))
            self.assertNotIn("reported success", text)
            self.assertNotIn("passed", text)

    def test_input_validation(self):
        for field, values in {
            "item_id": (True, 0, -1, "17", 1.0),
            "run_id": (False, 0, "100", 100.0),
            "date": ("2026-02-29", "20261231", None),
            "families": ((), [], (FAMILY, FAMILY), ("not a family",)),
        }.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    report.prepare_comment(dataclasses.replace(REPORT, **{field: value}))
        for pair in (
            dataclasses.replace(PAIR, outcome="success"),
            dataclasses.replace(PAIR, cleanup="complete"),
            dataclasses.replace(PAIR, elapsed_seconds=True),
            dataclasses.replace(PAIR, elapsed_seconds=-1),
            dataclasses.replace(PAIR, target_phases=SUCCESS[:4]),
            dataclasses.replace(PAIR, control_phases=list(SUCCESS)),
            dataclasses.replace(PAIR, control_phases=("success",) * 5),
        ):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                report.prepare_comment(dataclasses.replace(REPORT, families=(dataclasses.replace(FAMILY, pairs=(pair,)),)))
        with self.assertRaises(ValueError):
            report.prepare_comment(dataclasses.replace(REPORT, families=(
                dataclasses.replace(FAMILY, pairs=(PAIR,) * 4),)))

    def test_rejects_hostile_or_mismatched_links(self):
        for url in (
            "http://dev.azure.com/org/project/_build/results?buildId=100",
            "https://dev.azure.com.evil.example/org/project/_build/results?buildId=100",
            "https://dev.azure.com@evil.example/org/project/_build/results?buildId=100",
            "https://dev.azure.com:443/org/project/_build/results?buildId=100",
            "https://dev.azure.com/org/project/_build/results?buildId=101",
            "https://dev.azure.com/../project/_build/results?buildId=100",
            "https://dev.azure.com/org/project/_build/results?buildId=0100",
            "https://dev.azure.com/org/project/_build/results?buildId=100&buildId=100",
            "https://dev.azure.com/org/project/_build/results?buildId=100#fragment",
            'https://dev.azure.com/org/project/_build/results?buildId=100" onmouseover="evil',
            "https://dev.azure.com/org/project/_build/results?buildId=100\n",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                report.prepare_comment(dataclasses.replace(REPORT, pipeline_url=url))

    def test_rejects_freeform_text_and_marker_injection(self):
        for field in ("family", "region", "target", "system", "control"):
            for value in ("<script>alert(1)</script>", 'x" onclick="evil', "aks-sku-result:17:run:1",
                          "secret error text", "", "a" * 129):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    report.prepare_comment(dataclasses.replace(
                        REPORT, families=(dataclasses.replace(FAMILY, **{field: value}),)))

    def test_pure_and_deterministic(self):
        with patch("builtins.open", side_effect=AssertionError("unexpected file access")), \
             patch.object(socket, "create_connection", side_effect=AssertionError("unexpected network")):
            self.assertEqual(report.prepare_comment(REPORT), report.prepare_comment(REPORT))

    def test_preflight_blocker_and_target_only_remain_unverified(self):
        preflight = dataclasses.replace(FAMILY, region=None, target=None, system=None, control=None, pairs=())
        text = report.prepare_comment(dataclasses.replace(REPORT, families=(preflight,)))
        self.assertIn("region: unknown; target: unknown", text)
        unmatched = dataclasses.replace(FAMILY, control=None,
                                        pairs=(dataclasses.replace(PAIR, control_phases=None),))
        text = report.prepare_comment(dataclasses.replace(REPORT, families=(unmatched,)))
        self.assertIn("reported target-only success", text)
        self.assertIn("control not supplied", text)
        with self.assertRaises(ValueError):
            report.prepare_comment(dataclasses.replace(REPORT, families=(
                dataclasses.replace(FAMILY, control=None, pairs=(PAIR,)),)))

    def test_json_report_parser_rejects_unknown_fields(self):
        value = {
            "item_id": 17, "run_id": 100, "date": "2026-12-31",
            "pipeline_url": REPORT.pipeline_url,
            "families": [{"family": "Dav7", "region": "westus3", "target": "Standard_D2a_v7",
                          "system": "Standard_D4s_v5", "control": "Standard_D2s_v5",
                          "pairs": [{"outcome": "SUCCESS", "elapsed_seconds": 14400,
                                     "target_phases": ["SUCCESS"] * 5, "control_phases": ["SUCCESS"] * 5,
                                     "cleanup": "UNKNOWN"}]}],
        }
        self.assertEqual(report.prepare_comment(report.from_dict(value)), report.prepare_comment(REPORT))
        with self.assertRaises(ValueError):
            report.from_dict(dict(value, command="delete"))


if __name__ == "__main__":
    unittest.main()
