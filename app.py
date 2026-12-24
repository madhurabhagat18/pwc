import hashlib
import json
import mimetypes
from pathlib import Path

import pandas as pd
import streamlit as st

from ccp_client import (
    CcpApiError,
    CcpClient,
    CcpJobFailed,
    CcpJobTimeout,
    CcpSettings,
)
from reconciliation import (
    REVIEW_CATEGORIES,
    deduplicate_identical_ccp_rows,
    export_reconciled,
    filter_discrepant_proposed_changes,
    format_audit_export,
    ingest_run,
    init_db,
    load_baseline,
    normalize_baseline,
    normalize_id,
    record_decision,
)


ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "reconciliation.db"
DEFAULT_BASELINE = ROOT / "merged_normalized.csv"
OUTPUT_DIR = ROOT / "exports"


def display_review_value(value):
    if pd.isna(value):
        return "Missing"
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d")
    return str(value)


st.set_page_config(page_title="PwC: Billing & Reconciliation", layout="wide")
st.title("PwC: Billing & Reconciliation")
st.caption("Normalize source media files, review CCP exceptions, and confirm the final Prisma export.")

st.header("1. Normalize source files and submit to CCP")
st.caption(
    "Add Prisma planned, internal budget, CM360 actuals, and DV360 actuals. "
    "The app joins them into a normalized master and sends that file directly to CCP."
)
source_definitions = [
    ("planned", "Prisma planned"),
    ("budget", "Internal budget"),
    ("cm360", "CM360 actuals"),
    ("dv360", "DV360 actuals"),
]


def clear_selected_run():
    st.session_state.pop("selected_run_id", None)


source_uploads = {}
for row_start in range(0, len(source_definitions), 2):
    upload_columns = st.columns(2)
    for column_index, (source_type, label) in enumerate(source_definitions[row_start:row_start + 2]):
        with upload_columns[column_index]:
            source_uploads[source_type] = st.file_uploader(
                f"{label} (CSV, XLSX, or XLS)",
                type=["csv", "xlsx", "xls"],
                key=f"{source_type}_upload",
                on_change=clear_selected_run,
            )
with st.expander("Or use an existing normalized master file"):
    baseline_path_text = st.text_input("Baseline file path", str(DEFAULT_BASELINE))
reviewer_name = st.text_input("Reviewer name (used for the audit log)", key="reviewer_name")


def save_selected_baseline():
    selected_sources = {
        source_type: upload
        for source_type, upload in source_uploads.items()
        if upload is not None
    }
    if selected_sources:
        missing_sources = set(source_uploads) - set(selected_sources)
        if missing_sources:
            missing_labels = [
                label for source_type, label in source_definitions
                if source_type in missing_sources
            ]
            raise ValueError(f"Add all four source files. Missing: {', '.join(missing_labels)}")

        inputs_dir = ROOT / "inputs"
        inputs_dir.mkdir(parents=True, exist_ok=True)
        source_paths = {}
        source_digests = []
        for source_type, _label in source_definitions:
            upload = selected_sources[source_type]
            source_bytes = upload.getvalue()
            digest = hashlib.sha256(source_bytes).hexdigest()[:12]
            source_digests.append(digest)
            saved_name = Path(upload.name).name
            source_path = inputs_dir / f"{source_type}_{digest}_{saved_name}"
            source_path.write_bytes(source_bytes)
            source_paths[source_type] = source_path

        baseline_digest = hashlib.sha256("".join(source_digests).encode("ascii")).hexdigest()[:12]
        baseline_csv = inputs_dir / f"normalized_{baseline_digest}.csv"
        baseline_path = inputs_dir / f"normalized_{baseline_digest}.xlsx"
        normalized = normalize_baseline(
            source_paths["planned"],
            source_paths["budget"],
            source_paths["dv360"],
            source_paths["cm360"],
            baseline_csv,
            baseline_path,
        )
        placement_id_fallbacks = normalized.attrs.get("placement_id_fallbacks", [])
        if placement_id_fallbacks:
            fallback_details = "; ".join(
                f"{item['source']} {item['placement_id']} "
                f"({', '.join(item['differing_fields'])})"
                for item in placement_id_fallbacks[:10]
            )
            st.warning(
                f"Matched {len(placement_id_fallbacks)} source row(s) to a unique "
                "placement_id because other join fields differed. "
                f"Examples: {fallback_details}"
            )
    else:
        baseline_path = Path(baseline_path_text).expanduser()
    if not baseline_path.is_file():
        raise ValueError(f"Add the four source files or provide an existing normalized file: {baseline_path}")
    return baseline_path


def remember_pending_job(job_id, status_endpoint, baseline_path):
    st.session_state["ccp_pending_job"] = {
        "job_id": job_id,
        "status_endpoint": status_endpoint,
        "baseline_path": str(baseline_path),
    }


def warn_for_missing_ccp_rows(missing_count):
    if missing_count:
        st.warning(
            f"CCP omitted {missing_count} baseline placement(s). They were imported "
            "as Unable to Determine and require review; the omissions were recorded "
            "in the audit log."
        )


if st.button("Normalize and submit to CCP", type="primary"):
    status = None
    try:
        with st.status("Preparing normalized master for CCP...", expanded=True) as status:
            baseline_path = save_selected_baseline()
            baseline = load_baseline(baseline_path)
            file_bytes = baseline_path.read_bytes()
            content_type = mimetypes.guess_type(baseline_path.name)[0]
            status.update(label="Normalized master ready; submitting to CCP...", state="running")
            client = CcpClient(CcpSettings.from_env())
            ccp_payload = client.submit_and_wait(
                baseline_path.name,
                file_bytes,
                content_type,
                progress=lambda message: status.update(label=message, state="running"),
                on_job_created=lambda job_id, endpoint: remember_pending_job(
                    job_id, endpoint, baseline_path
                ),
            )
            ccp_payload, deduplicated_rows = deduplicate_identical_ccp_rows(ccp_payload)
            missing_ccp_count = max(0, len(baseline) - len(ccp_payload["rows"]))
            run_id = ingest_run(
                DEFAULT_DB,
                baseline_path,
                ccp_payload,
                reviewer_name or "system",
                deduplicated_rows=deduplicated_rows,
            )
            st.session_state["selected_run_id"] = run_id
            st.session_state.pop("ccp_pending_job", None)
            status.update(label=f"CCP completed; review run {run_id} is ready", state="complete")
        st.success(f"Imported CCP run {run_id}")
        warn_for_missing_ccp_rows(missing_ccp_count)
        if deduplicated_rows:
            st.warning(
                f"Removed {deduplicated_rows} identical duplicate CCP row(s). "
                "This adjustment was recorded in the audit log."
            )
    except CcpJobTimeout as exc:
        if status is not None:
            status.update(label=f"CCP job {exc.job_id} is still processing", state="running")
        st.warning(
            f"CCP job {exc.job_id} is still processing. The file was already submitted; "
            "use **Resume polling** to continue, and do not submit the file again."
        )
    except CcpJobFailed as exc:
        st.session_state.pop("ccp_pending_job", None)
        if status is not None:
            status.update(label=f"CCP job {exc.job_id} failed", state="error")
        st.error(
            f"{exc}. This job is terminal and cannot be resumed. Correct the reported "
            "CCP issue, then submit the file again."
        )
    except (CcpApiError, ValueError, OSError) as exc:
        if status is not None:
            status.update(label="Could not prepare or submit the normalized master", state="error")
        st.error(f"Normalization or CCP processing failed: {exc}")

with st.expander("Resume a running CCP job"):
    pending_job = st.session_state.get("ccp_pending_job", {})
    resume_job_id_input = st.text_input(
        "CCP job ID (paste it here if a previous wait timed out)",
        key="resume_job_id_input",
    )
    if st.button("Resume polling", key="resume_ccp_job"):
        try:
            job_id = resume_job_id_input.strip() or pending_job.get("job_id", "")
            if not job_id:
                raise ValueError("Enter a CCP job ID")
            stored_path = pending_job.get("baseline_path")
            if (
                pending_job.get("job_id") == job_id
                and stored_path
                and Path(stored_path).is_file()
            ):
                baseline_path = Path(stored_path)
            else:
                baseline_path = save_selected_baseline()
            baseline = load_baseline(baseline_path)
            remember_pending_job(
                job_id,
                pending_job.get("status_endpoint"),
                baseline_path,
            )
            with st.status(f"Resuming CCP job {job_id}...", expanded=True) as status:
                ccp_payload = CcpClient(CcpSettings.from_env()).wait_for_job(
                    job_id,
                    status_endpoint=pending_job.get("status_endpoint"),
                    progress=lambda message: status.update(label=message, state="running"),
                )
                ccp_payload, deduplicated_rows = deduplicate_identical_ccp_rows(
                    ccp_payload
                )
                missing_ccp_count = max(0, len(baseline) - len(ccp_payload["rows"]))
                run_id = ingest_run(
                    DEFAULT_DB,
                    baseline_path,
                    ccp_payload,
                    reviewer_name or "system",
                    deduplicated_rows=deduplicated_rows,
                )
                st.session_state["selected_run_id"] = run_id
                st.session_state.pop("ccp_pending_job", None)
                status.update(
                    label=f"CCP completed; review run {run_id} is ready",
                    state="complete",
                )
            st.success(f"Imported CCP run {run_id}")
            warn_for_missing_ccp_rows(missing_ccp_count)
            if deduplicated_rows:
                st.warning(
                    f"Removed {deduplicated_rows} identical duplicate CCP row(s). "
                    "This adjustment was recorded in the audit log."
                )
        except CcpJobTimeout as exc:
            st.warning(
                f"CCP job {exc.job_id} is still processing. Click **Resume polling** "
                "again later; do not submit the file again."
            )
        except CcpJobFailed as exc:
            st.session_state.pop("ccp_pending_job", None)
            st.error(
                f"{exc}. This job is terminal and cannot be resumed. Correct the "
                "reported CCP issue, then submit the file again."
            )
        except (CcpApiError, ValueError, OSError) as exc:
            st.error(f"Could not resume CCP job: {exc}")

conn = init_db(DEFAULT_DB)
runs = pd.read_sql_query(
    """SELECT id, run_timestamp, source_baseline, status, summary_json,
              mismatched_date_count
       FROM runs ORDER BY id DESC""",
    conn,
)
selected_run_id = st.session_state.get("selected_run_id")
if any(source_uploads.values()) and selected_run_id is None:
    conn.close()
    st.info(
        "New source files are staged. Previous review results are hidden until "
        "you submit these files to CCP."
    )
    st.stop()

if runs.empty:
    conn.close()
    st.stop()

run_options = {
    f"Run {int(row.id)} - {row.status} - {row.run_timestamp}": int(row.id)
    for row in runs.itertuples()
}
option_labels = list(run_options)
selected_index = next(
    (index for index, label in enumerate(option_labels) if run_options[label] == selected_run_id),
    0,
)
selected_label = st.selectbox("Review run", option_labels, index=selected_index)
run_id = run_options[selected_label]
run_record = runs.loc[runs["id"] == run_id].iloc[0]
run_status = run_record["status"]
baseline_for_run = Path(run_record["source_baseline"])
try:
    baseline_values = load_baseline(baseline_for_run)
except (OSError, ValueError) as exc:
    baseline_values = pd.DataFrame()
    st.warning(f"Could not load source values for comparison: {exc}")

try:
    summary = json.loads(run_record["summary_json"])
except (TypeError, json.JSONDecodeError):
    st.error("This run has an invalid stored CCP summary.")
    conn.close()
    st.stop()

metrics = st.columns(6)
for column, (label, key) in zip(metrics, [
    ("Total placements", "total_rows"),
    ("Clean", "clean"),
    ("Overspend", "overspend"),
    ("Underspend", "underspend"),
    ("Mismatched Date", "mismatched_date"),
    ("Unable to determine", "unable_to_determine"),
]):
    column.metric(label, summary.get(key, 0))

rows = pd.read_sql_query(
    """
    SELECT vr.placement_id, vr.categories_json, vr.recommendation, vr.proposed_changes_json,
           COALESCE(rd.decision, 'PENDING') AS decision,
           rd.reviewer_name AS reviewed_by, rd.comments, rd.decided_at AS reviewed_at
    FROM validation_rows vr
    LEFT JOIN review_decisions rd
      ON rd.run_id = vr.run_id AND rd.placement_id = vr.placement_id
    WHERE vr.run_id = ?
    ORDER BY vr.placement_id
    """,
    conn,
    params=(run_id,),
)
rows["categories"] = rows["categories_json"].map(json.loads)
st.header("2. Review exceptions")
category_filter = st.selectbox(
    "Filter by category",
    ["All exceptions", *sorted(REVIEW_CATEGORIES)],
)
all_exceptions = rows[
    rows["categories"].map(lambda categories: bool(set(categories) & REVIEW_CATEGORIES))
].copy()
filtered_rows = (
    all_exceptions if category_filter == "All exceptions"
    else all_exceptions[
        all_exceptions["categories"].map(lambda categories: category_filter in categories)
    ]
)
pending_count = int((all_exceptions["decision"] == "PENDING").sum())

if filtered_rows.empty:
    st.info("There are no exception rows in this category.")
else:
    placement_col, category_col, decision_col, accept_col, reject_col = st.columns(
        [1.8, 2.0, 1.4, 1.0, 1.0]
    )
    placement_col.markdown("**Placement**")
    category_col.markdown("**Category**")
    decision_col.markdown("**Decision**")
    accept_col.markdown("**Accept**")
    reject_col.markdown("**Reject**")

    for row in filtered_rows.itertuples(index=False):
        proposed_changes = json.loads(row.proposed_changes_json)
        placement_cell, category_cell, decision_cell, accept_cell, reject_cell = st.columns(
            [1.8, 2.0, 1.4, 1.0, 1.0]
        )
        placement_cell.write(row.placement_id)
        category_cell.write(", ".join(row.categories))
        decision_cell.write(row.decision)

        if row.decision in {"ACCEPTED", "REJECTED", "AUTO_CLEAN"}:
            st.caption(
                f"{row.decision} by {row.reviewed_by or 'system'}"
                + (f" at {row.reviewed_at}" if pd.notna(row.reviewed_at) else "")
            )
        if run_status == "OPEN" and set(row.categories) & REVIEW_CATEGORIES:
            with st.expander(
                f"Value discrepancies and corrective approach for {row.placement_id}",
                expanded=False,
            ):
                st.markdown("**Suggested corrective approach from CCP**")
                st.write(row.recommendation or "CCP did not provide a corrective approach.")

                matching_baseline = baseline_values[
                    baseline_values["placement_id"].map(normalize_id)
                    == normalize_id(row.placement_id)
                ] if "placement_id" in baseline_values else pd.DataFrame()
                source_row = None

                if matching_baseline.empty:
                    st.warning(f"No source values found for {row.placement_id}.")
                else:
                    source_row = matching_baseline.iloc[0]
                discrepant_changes = filter_discrepant_proposed_changes(
                    proposed_changes, source_row
                )
                if proposed_changes and discrepant_changes and source_row is not None:
                    proposed_rows = []
                    for column, value in discrepant_changes.items():
                        proposed_rows.append({
                            "Prisma column": column,
                            "Current value": display_review_value(source_row[column]),
                            "Value after acceptance": display_review_value(value),
                        })
                    st.dataframe(
                        pd.DataFrame(proposed_rows),
                        hide_index=True,
                        use_container_width=True,
                    )
                elif proposed_changes and source_row is not None:
                    st.info("No proposed Prisma fields have a mismatch or value outside tolerance.")
                elif not proposed_changes:
                    st.info("CCP did not propose any Prisma field changes.")

            with st.expander(f"Review notes for {row.placement_id}", expanded=False):
                existing_comments = row.comments if pd.notna(row.comments) else ""
                comments = st.text_area(
                    "Rejection reason / corrective action (required for rejection; optional for acceptance)",
                    value=existing_comments,
                    help=(
                        "Explain why you are rejecting the recommendation and, if possible, "
                        "what correction should be made instead."
                    ),
                    key=f"comments_{run_id}_{row.placement_id}",
                )
            if accept_cell.button(
                "Accept", key=f"accept_{run_id}_{row.placement_id}", use_container_width=True
            ):
                if not reviewer_name.strip():
                    st.error("Enter your name above before recording a decision.")
                else:
                    try:
                        record_decision(
                            DEFAULT_DB, run_id, row.placement_id, "ACCEPTED",
                            reviewer_name, comments,
                        )
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))
            if reject_cell.button(
                "Reject", key=f"reject_{run_id}_{row.placement_id}", use_container_width=True
            ):
                if not reviewer_name.strip():
                    st.error("Enter your name above before recording a decision.")
                elif not comments.strip():
                    st.error("Enter a rejection reason before recording a rejection.")
                else:
                    try:
                        record_decision(
                            DEFAULT_DB, run_id, row.placement_id, "REJECTED",
                            reviewer_name, comments,
                        )
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))
        st.divider()

st.divider()
if run_status == "OPEN":
    st.header("3. Confirm and download")
    st.subheader("Confirm final Prisma file")
    st.write(
        "Confirm is enabled after every Overspend, Underspend, Mismatched Date, "
        "and Unable to Determine row has a decision."
    )
    if st.button("Confirm and generate final files", type="primary", disabled=pending_count > 0):
        try:
            csv_path, xlsx_path, audit_path = export_reconciled(
                DEFAULT_DB, run_id, baseline_for_run, OUTPUT_DIR, reviewer_name
            )
            st.success("Run confirmed. Accepted proposed_changes were applied; rejected rows were left unchanged.")
            for label, path, mime in [
                ("Final Prisma CSV", csv_path, "text/csv"),
                ("Final Prisma Excel", xlsx_path, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                ("Audit log CSV", audit_path, "text/csv"),
            ]:
                st.download_button(
                    f"Download {label}",
                    data=path.read_bytes(),
                    file_name=path.name,
                    mime=mime,
                    key=f"download_{run_id}_{path.suffix}_{label}",
                )
            st.rerun()
        except (ValueError, OSError) as exc:
            st.error(f"Could not confirm and export: {exc}")
elif run_status == "CONFIRMED":
    st.success("This run has been confirmed. Its decisions are locked.")
    for name in [
        f"final_prisma_run_{run_id}.csv",
        f"final_prisma_run_{run_id}.xlsx",
        f"audit_log_run_{run_id}.csv",
    ]:
        path = OUTPUT_DIR / name
        if path.is_file():
            mime = (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                if path.suffix == ".xlsx" else "text/csv"
            )
            data = path.read_bytes()
            if name == f"audit_log_run_{run_id}.csv":
                try:
                    audit_events = pd.read_sql_query(
                        """SELECT * FROM audit_log
                           WHERE (run_id = ? OR run_id IS NULL)
                             AND action != 'AUTO_CLEAN'
                           ORDER BY id""",
                        conn,
                        params=(run_id,),
                    )
                    decisions = {
                        normalize_id(placement_id): decision
                        for placement_id, decision in conn.execute(
                            "SELECT placement_id, decision FROM review_decisions WHERE run_id = ?",
                            (run_id,),
                        ).fetchall()
                    }
                    original_baseline = load_baseline(baseline_for_run)
                    final_baseline = pd.read_csv(
                        OUTPUT_DIR / f"final_prisma_run_{run_id}.csv"
                    )
                    data = format_audit_export(
                        audit_events, original_baseline, final_baseline, decisions
                    ).to_csv(index=False).encode("utf-8")
                except (OSError, ValueError) as exc:
                    st.error(f"Could not format audit log for download: {exc}")
                    continue
            st.download_button(
                f"Download {name}",
                data=data,
                file_name=path.name,
                mime=mime,
                key=f"confirmed_download_{run_id}_{name}",
            )
else:
    st.warning(f"Run status is {run_status}; no new decisions can be recorded.")

conn.close()
