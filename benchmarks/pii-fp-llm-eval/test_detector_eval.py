import json
import tempfile
import unittest
from pathlib import Path

import run_detector_eval as pipeline


class DetectorAttributionTest(unittest.TestCase):
    def test_full_input_is_routed_to_speedy_when_flash_runs_out_of_resources(self):
        for reason in ("FLASH_GPU_MEMORY", "FLASH_CONTEXT_LIMIT"):
            with self.subTest(reason=reason):
                self.assertTrue(pipeline.needs_speedy(None, reason))
                vote = pipeline.occurrence_vote(
                    {"inputId": "one"}, {"one": (None, None, reason)}, {"one": (False, 0.9, None)}
                )
                self.assertEqual(vote["flashReasonCode"], reason)
                self.assertEqual(vote["judge"], "speedy")
                self.assertEqual(vote["verdict"], pipeline.FP)

    def test_shared_findings_and_cross_type_span_coverage(self):
        def occurrence(n, finding, source, pii_type, uid, start, others):
            return {
                "eventSeq": 1,
                "ordinal": n,
                "findingId": finding,
                "detector": source,
                "piiType": pii_type,
                "inputId": uid,
                "startPosition": start,
                "endPosition": start + 8,
                "inputError": None if uid else "DECRYPT_ERROR",
                "sameSpanOtherDetectors": others,
            }

        rows = [
            occurrence(1, "a", "PRESIDIO", "IBAN", "shared", 0, ["BARDS", "REGEX"]),
            occurrence(2, "a", "REGEX", "IBAN", "shared", 0, ["BARDS", "PRESIDIO"]),
            occurrence(3, "b", "BARDS", "BANK_ACCOUNT_IDENTIFIER", "bank", 0, ["PRESIDIO", "REGEX"]),
            occurrence(4, "a", "REGEX", "IBAN", "invalid", 20, []),
            occurrence(5, "c", "PRESIDIO", "IBAN", "valid", 40, []),
            occurrence(6, "d", "PRESIDIO", "IBAN", None, 60, []),
        ]
        flash = {
            "shared": (0, 0.79, None),
            "bank": (1, 0.90, None),
            "valid": (1, 0.80, None),
            "invalid": (0, 0.90, None),
        }
        speedy = {"shared": (1, None, None)}

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            pipeline.export(folder, {"runId": "test", "config": {"scanId": "test"}}, rows, flash, speedy)

            def read(name):
                return [json.loads(line) for line in (folder / name).read_text().splitlines()]

            findings = {r["findingId"]: r for r in read("verdicts.jsonl")}
            self.assertEqual(findings["a"]["contextsTotal"], 2)
            self.assertEqual(findings["a"]["verdict"], pipeline.REVIEW)
            self.assertEqual(
                findings["a"]["detectors"],
                [{"detector": "PRESIDIO", "occurrences": 1}, {"detector": "REGEX", "occurrences": 2}],
            )
            self.assertEqual(findings["d"]["reasonCode"], "INCOMPLETE_JUDGMENT")
            self.assertEqual(
                [r["judge"] for r in read("occurrences.jsonl")],
                ["speedy", "speedy", "flash", "flash", "flash", None],
            )

            totals = {r["detector"]: r for r in read("detectors.jsonl") if r["piiType"] is None}
            self.assertEqual(sum(r["occurrences"] for r in totals.values()), len(rows))
            self.assertEqual(totals["PRESIDIO"]["exclusiveTruePositiveFindings"], 1)
            self.assertEqual(totals["PRESIDIO"]["tpOccurrencesWithoutOtherDetectorAtSameSpan"], 1)
            self.assertEqual(totals["BARDS"]["tpOccurrencesAlsoValidForAnotherDetectorAtSameSpan"], 1)
