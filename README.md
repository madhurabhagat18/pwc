# Member 3 - HITL Media Reconciliation

The Streamlit app accepts Prisma planned, internal budget, CM360 actuals, and DV360
actuals files, normalizes them into a single master, and submits that workbook
directly to CCP. It then loads the validation result into the review database,
records a reviewer decision for each exception, and on confirmation exports the
final Prisma CSV/XLSX plus a timestamped audit log.

## Setup

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env and set the CCP endpoint and credentials
streamlit run app.py
```

Set the CCP configuration in `.env` (or in the process environment) before
starting the app:

- `CCP_JOBS_URL`, `CCP_CLIENT_ID`, and `CCP_CLIENT_SECRET` are required for an
  authenticated CCP request.
- If `CCP_TOKEN_URL` is set, the app requests an OAuth2 client-credentials token.
  Otherwise, `CCP_AUTH_MODE=headers` sends `X-Client-Id` and
  `X-Client-Secret` headers. Set `CCP_AUTH_MODE=basic` for HTTP Basic auth, or
  `CCP_AUTH_MODE=none` for a local mock. The credential header names can be
  changed with `CCP_CLIENT_ID_HEADER` and `CCP_CLIENT_SECRET_HEADER`.
- `CCP_FILE_FIELD` selects the multipart upload field (default `file`).
  `CCP_STATUS_URL` and `CCP_RESULT_URL` optionally override the job status and
  result URL patterns; include `{job_id}` to place the ID in a URL, or omit it
  to append the ID. Polling defaults to 2 seconds and times out after 120
  seconds; configure these with `CCP_POLL_INTERVAL_SECONDS` and
  `CCP_TIMEOUT_SECONDS`. If a wait times out, use **Resume a running CCP job**
  and the displayed job ID instead of submitting the file again.

Do not commit `.env` or paste credentials into source code. The `.env` file is
ignored by Git. Never share client secrets or access tokens in chat or logs.

On the main page, add all four source files (CSV, XLSX, or XLS), enter your
reviewer name, and click **Normalize and submit to CCP**. The app joins rows by
`client_id`, `billing_month`, `io_id`, `mos_id`, and `placement_id` (trimmed and
case-insensitive), keeps unmatched rows, and rejects duplicate keys within a
source. Key separators and billing-month formats are canonicalized before
matching. When those fields differ but a placement ID uniquely identifies one
existing row, the app joins by that ID and warns about the mismatched fields;
ambiguous or duplicate placement IDs are rejected. The uploaded source files
and normalized CSV/XLSX are saved locally
under `inputs/`; the app submits the normalized XLSX directly to CCP as
`multipart/form-data`, polls asynchronous jobs, and imports the completed result.
An existing normalized master path remains available as a fallback.

The CCP response can be wrapped under `json` or `payload`. Its `rows` array must
identify placements with `placement_id` and include `category`, `recommendation`,
and `proposed_changes`. The category set is `Clean`, `Overspend`, `Underspend`,
`Mismatched Date`, and `Unable to Determine`; the summary must include the matching
`mismatched_date` count. The `proposed_changes` object contains exact Prisma field
names and values; recommendation text is displayed for review and is never parsed
to infer updates. A Mismatched Date row may propose one or both planned flight
dates; only the fields CCP proposes are changed. The CCP response should cover
every baseline placement. If it omits any, the app adds them as **Unable to
Determine** with no proposed changes, requires a reviewer decision, and records
the omitted IDs in the audit log; missing rows are never assumed clean. Exact
duplicate rows with the same normalized `placement_id` and identical fields are
removed and recorded, while conflicting duplicates and unknown placement IDs are
rejected.

The review table shows only Overspend, Underspend, Mismatched Date, and Unable to
Determine rows, with **Accept** and **Reject** controls beside each. Clean rows
remain in the KPI totals and are recorded as `AUTO_CLEAN`, but are hidden from the
review table. Use the category filter to narrow the exceptions. Enter a reviewer
name before recording a decision. **Confirm and generate final files** becomes
available after every exception has a decision. Accepted rows apply only their
structured `proposed_changes`; rejected rows remain unchanged. The final Prisma
exports contain planned Prisma columns, with a separate CSV audit log recording
exception decisions, reviewer, timestamp, row, proposed changes, and export
events. Automatic Clean decisions remain internal and are not listed as rows in
the CSV audit log. Existing databases are migrated on startup to add the mismatch
count and support the new category and decision states.

## Build the baseline from raw source files (optional)

```powershell
python reconciliation.py normalize `
  --planned "<Teams files>\prisma_planned_2026_11_v5.csv" `
  --budget "<Teams files>\budget_sheet_2026_11_v5.csv" `
  --dv360 "<Teams files>\dv360_actuals_2026_11_v5.csv" `
  --cm360 "<Teams files>\cm360_actuals_2026_11_v5.csv" `
  --csv-output merged_normalized.csv `
  --xlsx-output merged_normalized.xlsx
```
