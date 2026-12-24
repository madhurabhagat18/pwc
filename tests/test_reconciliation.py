import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from reconciliation import (
    BASELINE_COLUMNS,
    REVIEW_CATEGORIES,
    deduplicate_identical_ccp_rows,
    export_reconciled,
    filter_discrepant_proposed_changes,
    format_audit_export,
    generate_sample_ccp,
    ingest_run,
    init_db,
    normalize_baseline,
    record_decision,
    PRISMA_COLUMNS,
    get_row_categories,
    validate_ccp,
    value_comparison_status,
)


ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "merged_normalized.csv"
SAMPLE_CCP = ROOT / "ccp_validation_sample.json"


class ReconciliationContractTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.db_path = self.root / "reconciliation.db"

    def tearDown(self):
        self.temp_dir.cleanup()

    def load_sample(self):
        return json.loads(SAMPLE_CCP.read_text(encoding="utf-8"))

    def test_audit_export_formats_field_changes_as_columns(self):
        original = pd.DataFrame([{
            "placement_id": "PL-1",
            "planned_start_date": "2026-11-01",
            "planned_end_date": "2026-11-30",
        }])
        final = original.copy()
        final.loc[0, "planned_start_date"] = "2026-11-02"
        final.loc[0, "planned_end_date"] = "2026-12-01"
        audit = pd.DataFrame([
            {
                "id": 1,
                "timestamp": "2026-12-01T00:00:00+00:00",
                "action": "REVIEW_DECISION",
                "run_id": 1,
                "placement_id": "PL-1",
                "actor": "Reviewer",
                "details": json.dumps({
                    "category": "Mismatched Date",
                    "decision": "ACCEPTED",
                    "proposed_changes": {
                        "planned_start_date": "2026-11-02",
                        "planned_end_date": "2026-12-01",
                    },
                    "comments": "Updated flight dates",
                }),
            },
            {
                "id": 2,
                "timestamp": "2026-12-01T00:01:00+00:00",
                "action": "RUN_IMPORTED",
                "run_id": 1,
                "placement_id": None,
                "actor": "Reviewer",
                "details": json.dumps({"total_rows": 1}),
            },
        ])

        exported = format_audit_export(
            audit, original, final, {"PL-1": "ACCEPTED"}
        )
        changes = exported[exported["changed_column"].notna()].set_index(
            "changed_column"
        )

        self.assertNotIn("details", exported.columns)
        self.assertEqual(changes.loc["planned_start_date", "previous_value"], "2026-11-01")
        self.assertEqual(changes.loc["planned_start_date", "new_value"], "2026-11-02")
        self.assertEqual(changes.loc["planned_start_date", "change_status"], "Applied")
        self.assertEqual(changes.loc["planned_end_date", "previous_value"], "2026-11-30")
        self.assertEqual(changes.loc["planned_end_date", "new_value"], "2026-12-01")
        import_row = exported.loc[exported["action"] == "RUN_IMPORTED"].iloc[0]
        self.assertEqual(import_row["event_details"], "total_rows=1")

        rejected_details = json.loads(audit.loc[0, "details"])
        rejected_details["decision"] = "REJECTED"
        rejected_audit = audit.iloc[[0]].copy()
        rejected_audit.loc[0, "details"] = json.dumps(rejected_details)
        rejected_export = format_audit_export(
            rejected_audit, original, original, {"PL-1": "REJECTED"}
        )
        self.assertEqual(rejected_export.loc[0, "decision"], "REJECTED")
        self.assertEqual(rejected_export.loc[0, "change_status"], "Rejected")

    def test_rejection_requires_a_reason(self):
        with self.assertRaisesRegex(ValueError, "rejection reason"):
            record_decision(
                self.db_path, 1, "PL-1", "REJECTED", "Reviewer", "  \n "
            )

    def test_comparison_status_respects_numeric_tolerance_and_exact_dates(self):
        self.assertEqual(value_comparison_status(100, 101.99), "Within tolerance level")
        self.assertEqual(value_comparison_status(100, 102), "Within tolerance level")
        self.assertEqual(value_comparison_status(100, 102.01), "Outside tolerance level")
        self.assertEqual(value_comparison_status(0, 0), "Match")
        self.assertEqual(value_comparison_status(0, 1), "Outside tolerance level")
        self.assertEqual(
            value_comparison_status("2026-11-01", "2026-11-01"), "Match"
        )
        self.assertEqual(
            value_comparison_status("2026-11-01", "2026-11-02"), "Mismatch"
        )
        self.assertEqual(value_comparison_status(None, 1), "Missing data")

    def test_proposed_changes_only_include_fields_with_discrepancies(self):
        source_values = pd.Series({
            "planned_spend": 10800,
            "actual_spend": 10980,
            "approved_budget_cap": 12000,
            "planned_impressions": 1200000,
            "actual_impressions": 1220000,
            "planned_end_date": "2026-11-25",
            "actual_end_date": "2026-11-28",
        })
        proposed_changes = {
            "planned_end_date": "2026-11-28",
            "planned_impressions": 1333333,
            "planned_spend": 12000,
        }

        filtered = filter_discrepant_proposed_changes(
            proposed_changes, source_values
        )

        self.assertEqual(filtered, {
            "planned_end_date": "2026-11-28",
            "planned_spend": 12000,
        })

    def write_source_files(self, planned, budget, dv360, cm360):
        paths = {}
        for source_type, rows in (
            ("planned", planned),
            ("budget", budget),
            ("dv360", dv360),
            ("cm360", cm360),
        ):
            path = self.root / f"{source_type}.csv"
            pd.DataFrame(rows).to_csv(path, index=False)
            paths[source_type] = path
        return paths

    def test_normalize_raw_sources_falls_back_to_unique_placement_and_keeps_unmatched(self):
        planned_fields = [
            "client_id", "client_name", "billing_month", "io_id", "io_name",
            "mos_id", "mos_month", "placement_id", "placement_name",
            "channel_platform", "planned_start_date", "planned_end_date",
            "planned_impressions", "planned_clicks", "planned_spend", "currency",
            "rate_type", "unit_rate",
        ]
        planned = [
            {field: "" for field in planned_fields} for _ in range(2)
        ]
        planned[0].update({
            "client_id": " c_1 ", "client_name": "Client", "billing_month": "Nov-2026",
            "io_id": "io_1", "io_name": "Plan IO", "mos_id": "mos_1",
            "mos_month": "2026-11", "placement_id": "pl_1",
            "placement_name": "Planned placement", "channel_platform": "social",
            "planned_start_date": "2026-11-01", "planned_end_date": "2026-11-30",
            "planned_impressions": "100", "planned_clicks": "5",
            "planned_spend": "USD 12.50", "currency": "usd", "rate_type": "CPM",
            "unit_rate": "1.25",
        })
        planned[1].update({
            "client_id": "c_1", "billing_month": "2026-11", "io_id": "plan-io",
            "io_name": "Plan IO", "mos_id": "mos1", "mos_month": "2026-11",
            "placement_id": "pl_2", "placement_name": "Second placement",
            "channel_platform": "social", "planned_start_date": "2026-11-01",
            "planned_end_date": "2026-11-30", "planned_impressions": "50",
            "planned_clicks": "2", "planned_spend": "5", "currency": "usd",
            "rate_type": "CPM", "unit_rate": "1",
        })
        budget = [{
            "client_id": "C-1", "client_name": "Budget client", "billing_month": "2026/11",
            "io_id": "IO-1", "mos_id": "MOS-1", "placement_id": "PL-1",
            "placement_name": "Budget placement", "channel_platform": "display",
            "budget_planned_impressions": "100", "budget_planned_spend": "12.5",
            "approved_budget_cap": "20", "currency": "usd",
        }, {
            "client_id": "c_1", "client_name": "Different IO", "billing_month": "2026-11",
            "io_id": "budget-io", "mos_id": "mos1", "placement_id": "PL-2",
            "placement_name": "Different IO placement", "channel_platform": "display",
            "budget_planned_impressions": "50", "budget_planned_spend": "6",
            "approved_budget_cap": "10", "currency": "usd",
        }, {
            "client_id": "c_1", "client_name": "Budget only", "billing_month": "2026-11",
            "io_id": "io3", "mos_id": "mos3", "placement_id": "budget_only",
            "placement_name": "Budget-only placement", "channel_platform": "display",
            "budget_planned_impressions": "30", "budget_planned_spend": "3",
            "approved_budget_cap": "5", "currency": "usd",
        }]
        actual = {
            "client_id": "c_1", "billing_month": "2026-11", "io_id": "io_1",
            "mos_id": "mos_1", "placement_id": "pl_1",
            "placement_name": "Actual placement", "actual_start_date": "2026-11-01",
            "actual_end_date": "2026-11-30", "actual_impressions": "90",
            "actual_clicks": "4", "currency": "usd",
        }
        cm360 = [{**actual, "cm360_reported_spend": "8"}]
        dv360 = [{**actual, "actual_spend": "9"}]
        paths = self.write_source_files(planned, budget, dv360, cm360)

        output_csv = self.root / "normalized.csv"
        output_xlsx = self.root / "normalized.xlsx"
        normalized = normalize_baseline(
            paths["planned"], paths["budget"], paths["dv360"], paths["cm360"],
            output_csv, output_xlsx,
        ).set_index(["placement_id", "io_id"])

        self.assertEqual(len(normalized), 3)
        self.assertEqual(normalized.loc[("PL-1", "IO-1"), "actual_spend"], 9)
        self.assertEqual(normalized.loc[("PL-1", "IO-1"), "delivery_source"], "DV360")
        self.assertEqual(normalized.loc[("PL-1", "IO-1"), "client_name"], "Client")
        self.assertEqual(normalized.loc[("PL-1", "IO-1"), "planned_spend"], 12.5)
        self.assertEqual(normalized.loc[("PL-2", "PLAN-IO"), "budget_planned_spend"], 6)
        self.assertNotIn(("PL-2", "BUDGET-IO"), normalized.index)
        self.assertIn(("BUDGET-ONLY", "IO3"), normalized.index)
        self.assertEqual(
            normalized.attrs["placement_id_fallbacks"],
            [{
                "source": "BUDGET",
                "placement_id": "PL-2",
                "differing_fields": ["io_id"],
            }],
        )
        self.assertTrue(output_csv.is_file())
        self.assertTrue(output_xlsx.is_file())

    def test_normalize_raw_sources_rejects_duplicate_keys_per_source(self):
        planned_row = {
            "client_id": "c1", "billing_month": "2026-11", "io_id": "io1",
            "io_name": "IO", "mos_id": "mos1", "mos_month": "2026-11",
            "placement_id": "pl1", "placement_name": "Placement",
            "channel_platform": "social", "planned_start_date": "2026-11-01",
            "planned_end_date": "2026-11-30", "planned_impressions": "1",
            "planned_clicks": "1", "planned_spend": "1", "currency": "usd",
            "rate_type": "CPM", "unit_rate": "1",
        }
        budget_row = {
            "client_id": "c1", "client_name": "Client", "billing_month": "2026-11",
            "io_id": "io1", "mos_id": "mos1", "placement_id": "pl1",
            "placement_name": "Placement", "channel_platform": "social",
            "budget_planned_impressions": "1", "budget_planned_spend": "1",
            "approved_budget_cap": "1", "currency": "usd",
        }
        actual_row = {
            "client_id": "c1", "billing_month": "2026-11", "io_id": "io1",
            "mos_id": "mos1", "placement_id": "pl1", "placement_name": "Placement",
            "actual_start_date": "2026-11-01", "actual_end_date": "2026-11-30",
            "actual_impressions": "1", "actual_clicks": "1", "currency": "usd",
            "actual_spend": "1",
        }
        paths = self.write_source_files(
            [planned_row, planned_row], [budget_row], [actual_row],
            [{**actual_row, "cm360_reported_spend": "1"}],
        )

        with self.assertRaisesRegex(ValueError, "duplicate matching IDs"):
            normalize_baseline(
                paths["planned"], paths["budget"], paths["dv360"], paths["cm360"],
                self.root / "normalized.csv", self.root / "normalized.xlsx",
            )

    def test_sample_and_generated_payload_use_new_contract(self):
        sample = validate_ccp(self.load_sample())
        self.assertEqual(sample["summary"]["mismatched_date"], 1)
        self.assertEqual(sample["summary"]["overspend"], 3)
        self.assertTrue(all("categories" in row for row in sample["rows"]))

        generated = validate_ccp(generate_sample_ccp(pd.read_csv(BASELINE)))
        self.assertEqual(generated["summary"]["mismatched_date"], 1)
        self.assertTrue(all("categories" in row for row in generated["rows"]))
        mismatched = next(
            row for row in generated["rows"]
            if "Mismatched Date" in get_row_categories(row)
        )
        self.assertEqual(mismatched["placement_id"], "PL-88437")
        self.assertEqual(
            set(mismatched["proposed_changes"]),
            {"planned_start_date", "planned_end_date"},
        )

    def test_validate_ccp_accepts_legacy_single_category_rows(self):
        payload = {
            "summary": {
                "total_rows": 1,
                "clean": 1,
                "overspend": 0,
                "underspend": 0,
                "mismatched_date": 0,
                "unable_to_determine": 0,
            },
            "rows": [{
                "placement_id": "PL-1",
                "category": "Clean",
                "recommendation": "",
                "proposed_changes": {},
            }],
        }
        validated = validate_ccp(payload)
        self.assertEqual(get_row_categories(validated["rows"][0]), ["Clean"])

    def test_sample_and_local_generator_use_categories_array(self):
        sample = validate_ccp(self.load_sample())
        self.assertTrue(all("categories" in row for row in sample["rows"]))

        baseline_row = {column: "" for column in BASELINE_COLUMNS}
        baseline_row["placement_id"] = "PL-1"
        generated = validate_ccp(
            generate_sample_ccp(pd.DataFrame([baseline_row]))
        )
        self.assertEqual(generated["rows"][0]["categories"], ["Clean"])

    def test_single_date_proposal_is_valid_and_only_updates_that_date(self):
        payload = self.load_sample()
        mismatch = next(
            row for row in payload["rows"]
            if "Mismatched Date" in get_row_categories(row)
        )
        mismatch["proposed_changes"] = {"planned_end_date": "2026-12-05"}
        validate_ccp(payload)

        run_id = ingest_run(self.db_path, BASELINE, payload, "Reviewer")
        for row in payload["rows"]:
            if not set(get_row_categories(row)) & REVIEW_CATEGORIES:
                continue
            decision = (
                "ACCEPTED"
                if row["placement_id"] == mismatch["placement_id"]
                else "REJECTED"
            )
            record_decision(self.db_path, run_id, row["placement_id"], decision, "Reviewer")

        csv_path, _, _ = export_reconciled(
            self.db_path, run_id, BASELINE, self.root / "exports", "Reviewer"
        )
        final_rows = pd.read_csv(csv_path).set_index("placement_id")
        original_rows = pd.read_csv(BASELINE).set_index("placement_id")
        placement_id = mismatch["placement_id"]
        self.assertEqual(
            final_rows.loc[placement_id, "planned_start_date"],
            original_rows.loc[placement_id, "planned_start_date"],
        )
        self.assertEqual(final_rows.loc[placement_id, "planned_end_date"], "2026-12-05")

    def test_mismatched_date_requires_at_least_one_date_change(self):
        payload = self.load_sample()
        mismatch = next(
            row for row in payload["rows"]
            if "Mismatched Date" in get_row_categories(row)
        )
        mismatch["proposed_changes"] = {}

        with self.assertRaisesRegex(ValueError, "at least one planned flight date"):
            validate_ccp(payload)

    def test_multi_category_row_persists_and_applies_combined_changes(self):
        payload = {
            "summary": {
                "total_rows": 1,
                "clean": 0,
                "overspend": 1,
                "underspend": 0,
                "mismatched_date": 1,
                "unable_to_determine": 0,
            },
            "rows": [{
                "placement_id": "PL-1",
                "categories": ["Overspend", "Mismatched Date"],
                "recommendation": "Correct the spend and flight end date.",
                "proposed_changes": {
                    "planned_end_date": "2026-12-05",
                    "planned_spend": 125.5,
                },
            }],
        }
        validate_ccp(payload)

        baseline = {column: "" for column in PRISMA_COLUMNS}
        baseline.update({
            "placement_id": "PL-1",
            "planned_start_date": "2026-11-01",
            "planned_end_date": "2026-11-30",
            "planned_spend": 100.0,
        })
        baseline_path = self.root / "baseline.csv"
        pd.DataFrame([baseline]).to_csv(baseline_path, index=False)
        run_id = ingest_run(self.db_path, baseline_path, payload, "Reviewer")
        conn = init_db(self.db_path)
        stored_categories = conn.execute(
            "SELECT categories_json FROM validation_rows WHERE run_id = ?",
            (run_id,),
        ).fetchone()[0]
        conn.close()
        self.assertEqual(json.loads(stored_categories), ["Overspend", "Mismatched Date"])

        record_decision(self.db_path, run_id, "PL-1", "ACCEPTED", "Reviewer")
        csv_path, _, audit_path = export_reconciled(
            self.db_path, run_id, baseline_path, self.root / "exports", "Reviewer"
        )
        final_row = pd.read_csv(csv_path).set_index("placement_id").loc["PL-1"]
        self.assertEqual(final_row["planned_end_date"], "2026-12-05")
        self.assertEqual(final_row["planned_spend"], 125.5)
        decision_audit = pd.read_csv(audit_path).query(
            "action == 'REVIEW_DECISION'"
        ).iloc[0]
        self.assertEqual(decision_audit["category"], "Overspend, Mismatched Date")

    def test_clean_cannot_be_combined_with_other_categories(self):
        payload = {
            "summary": {
                "total_rows": 1,
                "clean": 0,
                "overspend": 1,
                "underspend": 0,
                "mismatched_date": 0,
                "unable_to_determine": 0,
            },
            "rows": [{
                "placement_id": "PL-1",
                "categories": ["Clean", "Overspend"],
                "recommendation": "",
                "proposed_changes": {},
            }],
        }
        with self.assertRaisesRegex(ValueError, "Clean cannot be combined"):
            validate_ccp(payload)

    def test_missing_ccp_rows_are_imported_as_unable_to_determine_and_audited(self):
        payload = self.load_sample()
        missing_id = "PL-88402"
        payload["rows"] = [
            row for row in payload["rows"] if row["placement_id"] != missing_id
        ]
        payload["summary"]["total_rows"] -= 1
        payload["summary"]["clean"] -= 1

        run_id = ingest_run(self.db_path, BASELINE, payload, "Reviewer")

        conn = init_db(self.db_path)
        summary = json.loads(conn.execute(
            "SELECT summary_json FROM runs WHERE id = ?", (run_id,)
        ).fetchone()[0])
        missing_row = conn.execute(
            """SELECT vr.category, vr.recommendation, rd.decision
               FROM validation_rows vr
               JOIN review_decisions rd
                 ON rd.run_id = vr.run_id AND rd.placement_id = vr.placement_id
               WHERE vr.run_id = ? AND vr.placement_id = ?""",
            (run_id, missing_id),
        ).fetchone()
        audit_details = conn.execute(
            """SELECT details FROM audit_log
               WHERE run_id = ? AND action = 'CCP_ROWS_MISSING'""",
            (run_id,),
        ).fetchone()[0]
        row_count = conn.execute(
            "SELECT COUNT(*) FROM validation_rows WHERE run_id = ?", (run_id,)
        ).fetchone()[0]
        conn.close()

        self.assertEqual(summary["total_rows"], 42)
        self.assertEqual(summary["unable_to_determine"], 4)
        self.assertEqual(missing_row[0], "Unable to Determine")
        self.assertIn("CCP returned no validation row", missing_row[1])
        self.assertEqual(missing_row[2], "PENDING")
        self.assertEqual(row_count, 42)
        self.assertEqual(json.loads(audit_details), {
            "category": "Unable to Determine",
            "count": 1,
            "placement_ids": [missing_id],
        })

    def test_validate_ccp_rejects_duplicate_placement_rows(self):
        payload = self.load_sample()
        duplicate = payload["rows"][0].copy()
        payload["rows"].append(duplicate)
        payload["summary"]["total_rows"] += 1
        payload["summary"]["clean"] += 1

        with self.assertRaisesRegex(ValueError, "Duplicate CCP placement_id"):
            validate_ccp(payload)

    def test_identical_duplicate_rows_are_removed_before_validation(self):
        payload = self.load_sample()
        payload["rows"].append(payload["rows"][0].copy())

        normalized, removed_count = deduplicate_identical_ccp_rows(payload)

        self.assertEqual(removed_count, 1)
        self.assertEqual(len(normalized["rows"]), payload["summary"]["total_rows"])
        validate_ccp(normalized)

    def test_conflicting_duplicate_rows_are_not_removed(self):
        payload = self.load_sample()
        conflicting = payload["rows"][0].copy()
        conflicting["recommendation"] = "Different recommendation"
        payload["rows"].append(conflicting)

        with self.assertRaisesRegex(ValueError, "Conflicting duplicate CCP rows"):
            deduplicate_identical_ccp_rows(payload)

    def test_removed_duplicate_count_is_written_to_audit_log(self):
        payload = self.load_sample()
        payload["rows"].append(payload["rows"][0].copy())
        normalized, removed_count = deduplicate_identical_ccp_rows(payload)

        run_id = ingest_run(
            self.db_path,
            BASELINE,
            normalized,
            "Reviewer",
            deduplicated_rows=removed_count,
        )
        conn = init_db(self.db_path)
        details = conn.execute(
            """SELECT details FROM audit_log
               WHERE run_id = ? AND action = 'IDENTICAL_DUPLICATE_ROWS_REMOVED'""",
            (run_id,),
        ).fetchone()[0]
        conn.close()
        self.assertEqual(json.loads(details), {"count": 1})

    def test_export_applies_decimal_spend_to_integer_inferred_column(self):
        baseline = pd.read_csv(BASELINE)
        baseline["planned_spend"] = baseline["planned_spend"].round().astype("int64")
        baseline_path = self.root / "integer_spend.csv"
        baseline.to_csv(baseline_path, index=False)
        payload = validate_ccp(self.load_sample())
        run_id = ingest_run(self.db_path, baseline_path, payload, "Reviewer")

        for row in payload["rows"]:
            if not set(get_row_categories(row)) & REVIEW_CATEGORIES:
                continue
            decision = "ACCEPTED" if row["placement_id"] == "PL-88436" else "REJECTED"
            record_decision(
                self.db_path, run_id, row["placement_id"], decision, "Reviewer"
            )

        csv_path, _, _ = export_reconciled(
            self.db_path, run_id, baseline_path, self.root / "exports", "Reviewer"
        )
        final_rows = pd.read_csv(csv_path).set_index("placement_id")
        self.assertAlmostEqual(final_rows.loc["PL-88436", "planned_spend"], 12207.34)

    def test_mismatch_and_unit_rate_decisions_export_correctly(self):
        payload = validate_ccp(self.load_sample())
        run_id = ingest_run(self.db_path, BASELINE, payload, "Reviewer")

        conn = init_db(self.db_path)
        stored_counts = conn.execute(
            "SELECT mismatched_date_count FROM runs WHERE id = ?", (run_id,)
        ).fetchone()[0]
        decisions = dict(conn.execute(
            "SELECT placement_id, decision FROM review_decisions WHERE run_id = ?",
            (run_id,),
        ))
        conn.close()
        self.assertEqual(stored_counts, 1)
        self.assertEqual(decisions["PL-88401"], "AUTO_CLEAN")
        self.assertEqual(decisions["PL-88437"], "PENDING")
        with self.assertRaisesRegex(ValueError, "Only Overspend"):
            record_decision(
                self.db_path, run_id, "PL-88401", "ACCEPTED", "Reviewer"
            )

        with self.assertRaisesRegex(ValueError, "remaining exception"):
            export_reconciled(
                self.db_path, run_id, BASELINE, self.root / "exports"
            )

        for row in payload["rows"]:
            if not set(get_row_categories(row)) & REVIEW_CATEGORIES:
                continue
            decision = (
                "ACCEPTED"
                if row["placement_id"] in {"PL-88436", "PL-88437"}
                else "REJECTED"
            )
            record_decision(
                self.db_path, run_id, row["placement_id"], decision, "Reviewer"
            )

        conn = init_db(self.db_path)
        mismatch_decision = conn.execute(
            """SELECT decision, reviewer_name, decided_at FROM review_decisions
               WHERE run_id = ? AND placement_id = 'PL-88437'""",
            (run_id,),
        ).fetchone()
        mismatch_audit = conn.execute(
            """SELECT actor, timestamp, details FROM audit_log
               WHERE run_id = ? AND placement_id = 'PL-88437'
                 AND action = 'REVIEW_DECISION'""",
            (run_id,),
        ).fetchone()
        conn.close()
        self.assertEqual(mismatch_decision[0:2], ("ACCEPTED", "Reviewer"))
        reviewed_at = datetime.fromisoformat(mismatch_decision[2])
        self.assertEqual(reviewed_at.utcoffset(), timedelta(0))
        self.assertEqual(mismatch_audit[0], "Reviewer")
        self.assertEqual(datetime.fromisoformat(mismatch_audit[1]).utcoffset(), timedelta(0))
        self.assertEqual(json.loads(mismatch_audit[2])["proposed_changes"], {
            "planned_end_date": "2026-12-05",
            "planned_start_date": "2026-11-01",
        })

        csv_path, xlsx_path, audit_path = export_reconciled(
            self.db_path, run_id, BASELINE, self.root / "exports", "Reviewer"
        )
        final_rows = pd.read_csv(csv_path).set_index("placement_id")
        original_rows = pd.read_csv(BASELINE).set_index("placement_id")
        self.assertEqual(final_rows.loc["PL-88437", "planned_start_date"], "2026-11-01")
        self.assertEqual(final_rows.loc["PL-88437", "planned_end_date"], "2026-12-05")
        self.assertEqual(final_rows.loc["PL-88436", "planned_spend"], 12207.34)
        self.assertEqual(final_rows.loc["PL-88436", "unit_rate"], 10.1728)
        self.assertEqual(
            final_rows.loc["PL-88438", "planned_spend"],
            original_rows.loc["PL-88438", "planned_spend"],
        )
        audit = pd.read_csv(audit_path)
        decisions_audit = audit[audit["action"] == "REVIEW_DECISION"]
        self.assertTrue((decisions_audit["actor"] == "Reviewer").all())
        self.assertFalse((audit["action"] == "AUTO_CLEAN").any())
        self.assertTrue(csv_path.is_file())
        self.assertTrue(xlsx_path.is_file())
        self.assertTrue(audit_path.is_file())

    def test_existing_database_is_migrated(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_timestamp TEXT NOT NULL,
                source_baseline TEXT,
                summary_json TEXT,
                status TEXT NOT NULL DEFAULT 'OPEN'
            );
            CREATE TABLE validation_rows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                placement_id TEXT NOT NULL,
                category TEXT NOT NULL,
                recommendation TEXT NOT NULL,
                proposed_changes_json TEXT NOT NULL,
                FOREIGN KEY(run_id) REFERENCES runs(id),
                UNIQUE(run_id, placement_id)
            );
            CREATE TABLE review_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                placement_id TEXT NOT NULL,
                decision TEXT NOT NULL CHECK(decision IN ('ACCEPTED','REJECTED')),
                reviewer_name TEXT,
                comments TEXT,
                decided_at TEXT NOT NULL,
                FOREIGN KEY(run_id) REFERENCES runs(id),
                UNIQUE(run_id, placement_id)
            );
            CREATE TABLE audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                action TEXT NOT NULL,
                run_id INTEGER,
                placement_id TEXT,
                actor TEXT,
                details TEXT
            );
            INSERT INTO runs(run_timestamp, source_baseline, summary_json)
            VALUES ('2026-12-01T00:00:00+00:00', 'baseline.csv', '{}');
            INSERT INTO validation_rows
                (run_id, placement_id, category, recommendation, proposed_changes_json)
            VALUES
                (1, 'PL-CLEAN', 'Clean', '', '{}'),
                (1, 'PL-MISMATCH', 'Mismatched Date', 'Update dates', '{}');
        """)
        conn.commit()
        conn.close()

        conn = init_db(self.db_path)
        run_columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        mismatch_decision = conn.execute(
            """SELECT decision FROM review_decisions
               WHERE run_id = 1 AND placement_id = 'PL-MISMATCH'"""
        ).fetchone()[0]
        mismatch_categories = conn.execute(
            """SELECT categories_json FROM validation_rows
               WHERE run_id = 1 AND placement_id = 'PL-MISMATCH'"""
        ).fetchone()[0]
        clean_decision = conn.execute(
            """SELECT decision FROM review_decisions
               WHERE run_id = 1 AND placement_id = 'PL-CLEAN'"""
        ).fetchone()[0]
        clean_audit_count = conn.execute(
            """SELECT COUNT(*) FROM audit_log
               WHERE run_id = 1 AND placement_id = 'PL-CLEAN'
                 AND action = 'AUTO_CLEAN'"""
        ).fetchone()[0]
        validation_schema = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'validation_rows'"
        ).fetchone()[0]
        decision_schema = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'review_decisions'"
        ).fetchone()[0]
        conn.close()

        self.assertIn("mismatched_date_count", run_columns)
        self.assertEqual(clean_decision, "AUTO_CLEAN")
        self.assertEqual(mismatch_decision, "PENDING")
        self.assertEqual(json.loads(mismatch_categories), ["Mismatched Date"])
        self.assertEqual(clean_audit_count, 1)
        self.assertIn("Mismatched Date", validation_schema)
        self.assertIn("AUTO_CLEAN", decision_schema)


if __name__ == "__main__":
    unittest.main()
