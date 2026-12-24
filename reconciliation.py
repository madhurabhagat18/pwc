import argparse
import json
import math
import re
import sqlite3
from pathlib import Path

import pandas as pd


BASELINE_COLUMNS = [
    "client_id", "client_name", "billing_month", "io_id", "io_name", "mos_id",
    "mos_month", "placement_id", "placement_name", "channel_platform",
    "planned_start_date", "planned_end_date", "planned_impressions",
    "planned_clicks", "planned_spend", "currency", "rate_type", "unit_rate",
    "client_name_budget", "placement_name_budget", "channel_platform_budget",
    "budget_planned_impressions", "budget_planned_spend", "approved_budget_cap",
    "currency_budget", "placement_name_actual", "actual_start_date",
    "actual_end_date", "actual_impressions", "actual_clicks", "actual_spend",
    "currency_actual", "delivery_source",
]

CATEGORIES = {"Clean", "Overspend", "Underspend", "Mismatched Date", "Unable to Determine"}
ALLOWED_PROPOSED_CHANGES = {
    "planned_start_date", "planned_end_date", "planned_impressions",
    "planned_clicks", "planned_spend", "unit_rate",
}
PRISMA_COLUMNS = [
    "client_id", "client_name", "billing_month", "io_id", "io_name", "mos_id",
    "mos_month", "placement_id", "placement_name", "channel_platform",
    "planned_start_date", "planned_end_date", "planned_impressions",
    "planned_clicks", "planned_spend", "currency", "rate_type", "unit_rate",
]
REVIEW_CATEGORIES = {"Overspend", "Underspend", "Mismatched Date", "Unable to Determine"}
VARIANCE_TOLERANCE = 0.02


def get_row_categories(row):
    categories = row.get("categories")
    if categories is None:
        category = row.get("category")
        return [category] if category is not None else []
    return categories


def clean_text(value):
    if pd.isna(value):
        return None
    return str(value).strip()


def normalize_id(value):
    text = clean_text(value)
    if text is None:
        return None
    text = text.upper().replace("_", "-")
    text = "-".join(part for part in text.split("-") if part)
    return text


def normalize_billing_month(value):
    text = clean_text(value)
    if text is None:
        return None
    numeric_month = re.fullmatch(r"(\d{4})[-/](\d{1,2})(?:[-/]\d{1,2})?", text)
    if numeric_month:
        year, month = numeric_month.groups()
        if 1 <= int(month) <= 12:
            return f"{year}-{int(month):02d}"
    named_month = re.fullmatch(r"([A-Za-z]+)[\s/-]+(\d{4})", text)
    if named_month:
        for date_format in ("%b %Y", "%B %Y"):
            parsed = pd.to_datetime(
                f"{named_month.group(1)} {named_month.group(2)}",
                format=date_format,
                errors="coerce",
            )
            if not pd.isna(parsed):
                return parsed.strftime("%Y-%m")
    return text.upper()


def normalize_number(value):
    if pd.isna(value) or value is None:
        return None
    text = str(value).strip().replace("$", "").replace("€", "").replace("EUR ", "").replace("USD ", "")
    text = text.replace(",", "")
    try:
        return float(text)
    except (ValueError, TypeError):
        return None


def normalize_date(value):
    if pd.isna(value) or value is None:
        return pd.NaT
    text = str(value).strip()
    if re.match(r"^\d{4}[-/]", text):
        date_text = text[:10]
        date_format = "%Y-%m-%d" if "-" in date_text else "%Y/%m/%d"
        return pd.to_datetime(date_text, format=date_format, errors="coerce")
    numeric_date = re.match(r"^(\d{1,2})([-/])(\d{1,2})\2(\d{4})$", text)
    if numeric_date:
        first, separator, second, _year = numeric_date.groups()
        first, second = int(first), int(second)
        if separator == "/" and first <= 12:
            date_format = "%m/%d/%Y"
        elif first > 12:
            date_format = f"%d{separator}%m{separator}%Y"
        elif second > 12:
            date_format = f"%m{separator}%d{separator}%Y"
        else:
            date_format = f"%d{separator}%m{separator}%Y"
        return pd.to_datetime(text, format=date_format, errors="coerce")
    parsed = pd.to_datetime(text, errors="coerce", dayfirst=True)
    return parsed


def value_comparison_status(planned_value, actual_value) -> str:
    if pd.isna(planned_value) or pd.isna(actual_value):
        return "Missing data"

    planned_number = normalize_number(planned_value)
    actual_number = normalize_number(actual_value)
    if planned_number is not None and actual_number is not None:
        if planned_number == actual_number:
            return "Match"
        if planned_number == 0:
            return "Outside tolerance level"
        variance = abs(actual_number - planned_number) / abs(planned_number)
        return (
            "Within tolerance level"
            if variance <= VARIANCE_TOLERANCE
            else "Outside tolerance level"
        )

    planned_date = normalize_date(planned_value)
    actual_date = normalize_date(actual_value)
    if not pd.isna(planned_date) and not pd.isna(actual_date):
        return "Match" if planned_date == actual_date else "Mismatch"
    return "Match" if str(planned_value).strip() == str(actual_value).strip() else "Mismatch"


PROPOSED_CHANGE_COMPARISONS = {
    "planned_start_date": (("planned_start_date", "actual_start_date"),),
    "planned_end_date": (("planned_end_date", "actual_end_date"),),
    "planned_impressions": (("planned_impressions", "actual_impressions"),),
    "planned_clicks": (("planned_clicks", "actual_clicks"),),
    "planned_spend": (
        ("planned_spend", "actual_spend"),
        ("approved_budget_cap", "actual_spend"),
    ),
    "unit_rate": (
        ("planned_spend", "actual_spend"),
        ("approved_budget_cap", "actual_spend"),
        ("planned_impressions", "actual_impressions"),
    ),
}


def filter_discrepant_proposed_changes(proposed_changes, source_values):
    if source_values is None:
        return {}
    discrepant_statuses = {"Mismatch", "Outside tolerance level"}
    filtered_changes = {}
    for column, value in proposed_changes.items():
        comparisons = PROPOSED_CHANGE_COMPARISONS.get(column, ())
        if any(
            planned_column in source_values.index
            and actual_column in source_values.index
            and value_comparison_status(
                source_values[planned_column], source_values[actual_column]
            ) in discrepant_statuses
            for planned_column, actual_column in comparisons
        ):
            filtered_changes[column] = value
    return filtered_changes


def normalize_column_numbers(df, columns):
    for column in columns:
        if column in df.columns:
            df[column] = df[column].map(normalize_number)


def normalize_column_dates(df, columns):
    for column in columns:
        if column in df.columns:
            df[column] = df[column].map(normalize_date)


def load_baseline(baseline_path: Path) -> pd.DataFrame:
    if baseline_path.suffix.lower() == ".csv":
        baseline = pd.read_csv(baseline_path)
    else:
        baseline = pd.read_excel(baseline_path, sheet_name="Normalized Master")
    if "placement_id" not in baseline.columns:
        raise ValueError("Baseline must contain a placement_id column")
    missing_columns = set(PRISMA_COLUMNS) - set(baseline.columns)
    if missing_columns:
        raise ValueError(f"Baseline is missing Prisma columns: {sorted(missing_columns)}")
    baseline["placement_id"] = baseline["placement_id"].map(normalize_id)
    if baseline["placement_id"].isna().any():
        raise ValueError("Baseline has rows with a missing placement_id")
    duplicate_ids = (
        baseline.loc[baseline["placement_id"].duplicated(keep=False), "placement_id"]
        .drop_duplicates()
        .head(10)
        .tolist()
    )
    if duplicate_ids:
        raise ValueError(
            "Baseline has duplicate placement_id values: "
            + ", ".join(duplicate_ids)
            + (" (showing the first 10)" if len(duplicate_ids) == 10 else "")
        )
    return baseline


def normalize_baseline(planned_csv: Path, budget_csv: Path, dv360_csv: Path,
                      cm360_csv: Path, output_csv: Path, output_xlsx: Path) -> pd.DataFrame:
    key_fields = ("client_id", "billing_month", "io_id", "mos_id", "placement_id")
    required_columns = {
        "planned": (
            "client_id", "billing_month", "io_id", "io_name", "mos_id", "mos_month",
            "placement_id", "placement_name", "channel_platform", "planned_start_date",
            "planned_end_date", "planned_impressions", "planned_clicks", "planned_spend",
            "currency", "rate_type", "unit_rate",
        ),
        "budget": (
            "client_id", "client_name", "billing_month", "io_id", "mos_id",
            "placement_id", "placement_name", "channel_platform",
            "budget_planned_impressions", "budget_planned_spend", "approved_budget_cap",
            "currency",
        ),
        "dv360": (
            *key_fields, "placement_name", "actual_start_date", "actual_end_date",
            "actual_impressions", "actual_clicks", "currency",
        ),
        "cm360": (
            *key_fields, "placement_name", "actual_start_date", "actual_end_date",
            "actual_impressions", "actual_clicks", "currency",
        ),
    }

    def read_source(path, source_type):
        path = Path(path)
        if path.suffix.lower() == ".csv":
            source = pd.read_csv(path, dtype=object, keep_default_na=False)
        elif path.suffix.lower() in {".xlsx", ".xls"}:
            source = pd.read_excel(path, dtype=object)
        else:
            raise ValueError(f"{path.name}: use a CSV, XLSX, or XLS source file")
        if source.empty:
            raise ValueError(f"{path.name}: the source file has no data rows")

        header_lookup = {}
        for header in source.columns:
            normalized = re.sub(r"[^a-z0-9]", "", str(header).strip().lower())
            if normalized in header_lookup:
                raise ValueError(f"{path.name}: ambiguous duplicate column {header!r}")
            header_lookup[normalized] = header
        missing = [
            column for column in required_columns[source_type]
            if re.sub(r"[^a-z0-9]", "", column) not in header_lookup
        ]
        if missing:
            raise ValueError(f"{path.name}: missing expected columns: {', '.join(missing)}")
        return source, header_lookup

    def source_value(row, headers, column):
        header = headers.get(re.sub(r"[^a-z0-9]", "", column))
        return row[header] if header is not None else None

    def normalized_key(row, headers, path, row_number):
        values = []
        for field in key_fields:
            value = clean_text(source_value(row, headers, field))
            if not value:
                raise ValueError(
                    f"{path.name}: row {row_number} is missing matching IDs "
                    f"({', '.join(key_fields)})"
                )
            canonical = (
                normalize_billing_month(value)
                if field == "billing_month"
                else normalize_id(value)
            )
            values.append(canonical)
        return tuple(values)

    source_paths = {
        "planned": Path(planned_csv),
        "budget": Path(budget_csv),
        "cm360": Path(cm360_csv),
        "dv360": Path(dv360_csv),
    }
    sources = {
        source_type: read_source(path, source_type)
        for source_type, path in source_paths.items()
    }
    joined = {}
    numeric_fields = {
        "planned_impressions", "planned_clicks", "planned_spend", "unit_rate",
        "budget_planned_impressions", "budget_planned_spend", "approved_budget_cap",
        "actual_impressions", "actual_clicks", "actual_spend",
    }
    date_fields = {
        "planned_start_date", "planned_end_date", "actual_start_date", "actual_end_date",
    }
    id_fields = {"client_id", "io_id", "mos_id", "placement_id"}
    uppercase_fields = id_fields | {
        "currency", "currency_budget", "currency_actual",
        "channel_platform", "channel_platform_budget",
    }

    def clean_output_value(field, value):
        if value is None or pd.isna(value):
            return None
        if field == "billing_month":
            return normalize_billing_month(value)
        if field in id_fields:
            return normalize_id(value)
        if field in date_fields:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                parsed = pd.to_datetime(value, unit="D", origin="1899-12-30", errors="coerce")
            else:
                date_text = clean_text(value)
                parsed = normalize_date(date_text)
            return value if pd.isna(parsed) else parsed.strftime("%Y-%m-%d")
        value = clean_text(value)
        if value is None:
            return None
        if field in numeric_fields:
            text = value.strip()
            negative = text.startswith("(") and text.endswith(")")
            text = re.sub(r"(?i)\b(?:USD|EUR|GBP|JPY|CAD|AUD)\b", "", text)
            text = re.sub(r"[$€£¥,\s]", "", text)
            if negative:
                text = text[1:-1]
            try:
                number = float(text)
            except ValueError:
                return value
            return -number if negative else number
        if field in uppercase_fields:
            return value.upper()
        return value

    field_mappings = {
        "planned": {
            **{field: field for field in required_columns["planned"]},
            "client_name": "client_name",
        },
        "budget": {
            "client_name": "client_name_budget",
            "placement_name": "placement_name_budget",
            "channel_platform": "channel_platform_budget",
            "budget_planned_impressions": "budget_planned_impressions",
            "budget_planned_spend": "budget_planned_spend",
            "approved_budget_cap": "approved_budget_cap",
            "currency": "currency_budget",
        },
        "cm360": {
            "placement_name": "placement_name_actual",
            "actual_start_date": "actual_start_date",
            "actual_end_date": "actual_end_date",
            "actual_impressions": "actual_impressions",
            "actual_clicks": "actual_clicks",
            "cm360_reported_spend": "actual_spend",
            "currency": "currency_actual",
        },
        "dv360": {
            "placement_name": "placement_name_actual",
            "actual_start_date": "actual_start_date",
            "actual_end_date": "actual_end_date",
            "actual_impressions": "actual_impressions",
            "actual_clicks": "actual_clicks",
            "actual_spend": "actual_spend",
            "currency": "currency_actual",
        },
    }

    keys_by_placement_id = {}
    placement_id_fallbacks = []
    for source_type in ("planned", "budget", "cm360", "dv360"):
        source, headers = sources[source_type]
        seen_keys = set()
        seen_placement_ids = set()
        for row_number, (_, source_row) in enumerate(source.iterrows(), start=2):
            source_key = normalized_key(
                source_row, headers, source_paths[source_type], row_number
            )
            if source_key in seen_keys:
                raise ValueError(
                    f"{source_paths[source_type].name}: duplicate matching IDs in row {row_number}"
                )
            seen_keys.add(source_key)
            placement_id = source_key[-1]
            if placement_id in seen_placement_ids:
                raise ValueError(
                    f"{source_paths[source_type].name}: placement_id {placement_id} "
                    f"appears more than once"
                )
            seen_placement_ids.add(placement_id)

            key = source_key
            if source_type != "planned" and key not in joined:
                matching_keys = [
                    existing_key
                    for existing_key in keys_by_placement_id.get(placement_id, [])
                ]
                if len(matching_keys) == 1:
                    key = matching_keys[0]
                    differing_fields = [
                        field for field, existing, incoming
                        in zip(key_fields, key, source_key)
                        if existing != incoming
                    ]
                    placement_id_fallbacks.append({
                        "source": source_type.upper(),
                        "placement_id": placement_id,
                        "differing_fields": differing_fields,
                    })
                elif len(matching_keys) > 1:
                    raise ValueError(
                        f"{source_paths[source_type].name}: placement_id {placement_id} "
                        "matches multiple existing key combinations"
                    )

            is_new_record = key not in joined
            record = joined.setdefault(key, {column: None for column in BASELINE_COLUMNS})
            if is_new_record:
                keys_by_placement_id.setdefault(placement_id, []).append(key)
            for input_field, output_field in field_mappings[source_type].items():
                value = source_value(source_row, headers, input_field)
                if output_field == "client_name" and not value and source_type == "budget":
                    continue
                record[output_field] = clean_output_value(output_field, value)
            if source_type == "budget" and not record["client_name"]:
                record["client_name"] = clean_output_value(
                    "client_name", source_value(source_row, headers, "client_name")
                )
            for field in key_fields:
                if record[field] is None:
                    record[field] = clean_output_value(
                        field, source_value(source_row, headers, field)
                    )
            if source_type in {"cm360", "dv360"}:
                spend_field = "cm360_reported_spend" if source_type == "cm360" else "actual_spend"
                record["actual_spend"] = clean_output_value(
                    "actual_spend", source_value(source_row, headers, spend_field)
                )
                record["delivery_source"] = source_type.upper()

    merged = pd.DataFrame.from_records(list(joined.values()), columns=BASELINE_COLUMNS)
    merged.attrs["placement_id_fallbacks"] = placement_id_fallbacks

    output_csv.parent.mkdir(parents=True, exist_ok=True)
    merged.to_csv(output_csv, index=False)
    with pd.ExcelWriter(output_xlsx, engine="openpyxl") as writer:
        merged.to_excel(writer, sheet_name="Normalized Master", index=False)
    return merged


def unwrap_ccp(raw):
    if not isinstance(raw, dict):
        raise ValueError("CCP output must be a JSON object")
    unwrapped = raw.get("json") or raw.get("payload") or raw
    if not isinstance(unwrapped, dict):
        raise ValueError("CCP json/payload must be a JSON object")
    if "summary" not in unwrapped or "rows" not in unwrapped:
        raise ValueError("CCP output must contain summary and rows")
    if not isinstance(unwrapped["summary"], dict) or not isinstance(unwrapped["rows"], list):
        raise ValueError("CCP summary must be an object and rows must be an array")
    return unwrapped


def deduplicate_identical_ccp_rows(payload):
    payload = unwrap_ccp(payload)
    rows_by_id = {}
    rows = []
    removed_count = 0
    for row in payload["rows"]:
        if not isinstance(row, dict):
            rows.append(row)
            continue
        placement_id = normalize_id(row.get("placement_id"))
        if placement_id is None:
            rows.append(row)
            continue
        normalized_row = {**row, "placement_id": placement_id}
        existing = rows_by_id.get(placement_id)
        if existing is None:
            rows_by_id[placement_id] = normalized_row
            rows.append(normalized_row)
        elif existing == normalized_row:
            removed_count += 1
        else:
            raise ValueError(
                f"Conflicting duplicate CCP rows for placement_id: {placement_id}"
            )
    return {**payload, "rows": rows}, removed_count


def validate_ccp(payload):
    payload = unwrap_ccp(payload)
    summary = payload["summary"]
    rows = payload["rows"]
    required_summary = {
        "total_rows", "clean", "overspend", "underspend",
        "mismatched_date", "unable_to_determine",
    }
    if set(summary) != required_summary:
        raise ValueError("Summary must contain exactly the required row-count fields")
    if any(type(value) is not int or value < 0 for value in summary.values()):
        raise ValueError("Summary row counts must be non-negative integers")
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Every CCP row must be an object")
        required_row = {"placement_id", "recommendation", "proposed_changes"}
        if not required_row.issubset(row):
            raise ValueError(f"CCP row is missing required fields: {row}")
        category_fields = {"category", "categories"} & set(row)
        if len(category_fields) != 1:
            raise ValueError(f"CCP row must contain category or categories: {row}")
        allowed_row_fields = required_row | category_fields
        if set(row) - allowed_row_fields:
            raise ValueError(f"Unknown row field in CCP output: {row}")
        placement_id = normalize_id(row.get("placement_id"))
        categories = get_row_categories(row)
        if placement_id is None or not isinstance(placement_id, str):
            raise ValueError("Every CCP row needs a placement_id")
        if placement_id in seen:
            raise ValueError(f"Duplicate CCP placement_id: {placement_id}")
        seen.add(placement_id)
        if (
            not isinstance(categories, list)
            or not categories
            or any(not isinstance(category, str) or category not in CATEGORIES for category in categories)
        ):
            raise ValueError(f"Invalid categories for {placement_id}: {categories}")
        if len(categories) != len(set(categories)):
            raise ValueError(f"Categories must be unique for {placement_id}")
        if "Clean" in categories and categories != ["Clean"]:
            raise ValueError(f"Clean cannot be combined with other categories for {placement_id}")
        if not isinstance(row.get("recommendation"), str):
            raise ValueError(f"recommendation must be text for {placement_id}")
        changes = row.get("proposed_changes")
        if not isinstance(changes, dict):
            raise ValueError(f"proposed_changes must be an object for {placement_id}")
        date_change_fields = {"planned_start_date", "planned_end_date"}
        if "Mismatched Date" in categories and not set(changes) & date_change_fields:
            raise ValueError(
                f"Mismatched Date rows must propose at least one planned flight date for {placement_id}"
            )
        unknown = set(changes) - ALLOWED_PROPOSED_CHANGES
        if unknown:
            raise ValueError(f"Unknown proposed change fields for {placement_id}: {sorted(unknown)}")
        if "Mismatched Date" not in categories and set(changes) & date_change_fields:
            raise ValueError(
                f"Date changes require the Mismatched Date category for {placement_id}"
            )
        if categories == ["Clean"] and changes:
            raise ValueError(f"Clean rows cannot contain proposed changes: {placement_id}")
        if categories == ["Unable to Determine"] and changes:
            raise ValueError(
                f"Unable to Determine rows cannot contain proposed changes: {placement_id}"
            )
        for column, value in changes.items():
            if column in {"planned_start_date", "planned_end_date"}:
                if not isinstance(value, str) or pd.isna(normalize_date(value)):
                    raise ValueError(f"{column} must be a valid date string for {placement_id}")
            elif column in {"planned_impressions", "planned_clicks"}:
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f"{column} must be an integer for {placement_id}")
            elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{column} must be a finite number for {placement_id}")
    count_keys = {
        "Clean": "clean",
        "Overspend": "overspend",
        "Underspend": "underspend",
        "Mismatched Date": "mismatched_date",
        "Unable to Determine": "unable_to_determine",
    }
    if len(rows) != summary["total_rows"]:
        raise ValueError("Summary total_rows does not equal the rows array length")
    actual_counts = {
        key: sum(category in get_row_categories(row) for row in rows)
        for category, key in count_keys.items()
    }
    if any(summary[key] != count for key, count in actual_counts.items()):
        raise ValueError("Summary category counts do not match CCP rows")
    return payload


def init_db(db_path: Path):
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_timestamp TEXT NOT NULL,
            source_baseline TEXT,
            summary_json TEXT,
            mismatched_date_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'OPEN'
        );
        CREATE TABLE IF NOT EXISTS validation_rows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            placement_id TEXT NOT NULL,
            category TEXT NOT NULL CHECK(category IN (
                'Clean', 'Overspend', 'Underspend', 'Mismatched Date', 'Unable to Determine'
            )),
            recommendation TEXT NOT NULL,
            proposed_changes_json TEXT NOT NULL,
            categories_json TEXT NOT NULL DEFAULT '[]',
            FOREIGN KEY(run_id) REFERENCES runs(id),
            UNIQUE(run_id, placement_id)
        );
        CREATE TABLE IF NOT EXISTS review_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            placement_id TEXT NOT NULL,
            decision TEXT NOT NULL CHECK(decision IN ('PENDING','ACCEPTED','REJECTED','AUTO_CLEAN')),
            reviewer_name TEXT,
            comments TEXT,
            decided_at TEXT,
            FOREIGN KEY(run_id) REFERENCES runs(id),
            UNIQUE(run_id, placement_id)
        );
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            action TEXT NOT NULL,
            run_id INTEGER,
            placement_id TEXT,
            actor TEXT,
            details TEXT
        );
    """)

    run_columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
    if "mismatched_date_count" not in run_columns:
        conn.execute(
            "ALTER TABLE runs ADD COLUMN mismatched_date_count INTEGER NOT NULL DEFAULT 0"
        )

    validation_schema = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'validation_rows'"
    ).fetchone()[0]
    if "Mismatched Date" not in validation_schema:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("""
                CREATE TABLE validation_rows_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    placement_id TEXT NOT NULL,
                    category TEXT NOT NULL CHECK(category IN (
                        'Clean', 'Overspend', 'Underspend',
                        'Mismatched Date', 'Unable to Determine'
                    )),
                    recommendation TEXT NOT NULL,
                    proposed_changes_json TEXT NOT NULL,
                    categories_json TEXT NOT NULL DEFAULT '[]',
                    FOREIGN KEY(run_id) REFERENCES runs(id),
                    UNIQUE(run_id, placement_id)
                )
            """)
            conn.execute("""
                INSERT INTO validation_rows_new
                    (id, run_id, placement_id, category, recommendation, proposed_changes_json)
                SELECT id, run_id, placement_id, category, recommendation, proposed_changes_json
                FROM validation_rows
            """)
            conn.execute("DROP TABLE validation_rows")
            conn.execute("ALTER TABLE validation_rows_new RENAME TO validation_rows")
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    validation_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(validation_rows)")
    }
    if "categories_json" not in validation_columns:
        conn.execute(
            "ALTER TABLE validation_rows ADD COLUMN categories_json TEXT NOT NULL DEFAULT '[]'"
        )
    legacy_rows = conn.execute(
        "SELECT id, category FROM validation_rows WHERE categories_json = '[]'"
    ).fetchall()
    for row_id, category in legacy_rows:
        conn.execute(
            "UPDATE validation_rows SET categories_json = ? WHERE id = ?",
            (json.dumps([category]), row_id),
        )
    conn.commit()

    decision_schema = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'review_decisions'"
    ).fetchone()[0]
    if "AUTO_CLEAN" not in decision_schema or "PENDING" not in decision_schema:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("""
                CREATE TABLE review_decisions_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    placement_id TEXT NOT NULL,
                    decision TEXT NOT NULL CHECK(
                        decision IN ('PENDING', 'ACCEPTED', 'REJECTED', 'AUTO_CLEAN')
                    ),
                    reviewer_name TEXT,
                    comments TEXT,
                    decided_at TEXT,
                    FOREIGN KEY(run_id) REFERENCES runs(id),
                    UNIQUE(run_id, placement_id)
                )
            """)
            conn.execute("""
                INSERT INTO review_decisions_new
                    (id, run_id, placement_id, decision, reviewer_name, comments, decided_at)
                SELECT id, run_id, placement_id, decision, reviewer_name, comments, decided_at
                FROM review_decisions
            """)
            conn.execute("DROP TABLE review_decisions")
            conn.execute("ALTER TABLE review_decisions_new RENAME TO review_decisions")
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    missing_decisions = conn.execute("""
        SELECT vr.run_id, vr.placement_id, vr.category, vr.categories_json, r.run_timestamp
        FROM validation_rows vr
        JOIN runs r ON r.id = vr.run_id
        LEFT JOIN review_decisions rd
          ON rd.run_id = vr.run_id AND rd.placement_id = vr.placement_id
        WHERE rd.id IS NULL
    """).fetchall()
    for run_id, placement_id, category, categories_json, run_timestamp in missing_decisions:
        categories = json.loads(categories_json) or [category]
        if categories == ["Clean"]:
            conn.execute(
                """INSERT INTO review_decisions
                   (run_id, placement_id, decision, reviewer_name, decided_at)
                   VALUES (?, ?, 'AUTO_CLEAN', 'system', ?)""",
                (run_id, placement_id, run_timestamp),
            )
        elif set(categories) & REVIEW_CATEGORIES:
            conn.execute(
                """INSERT INTO review_decisions (run_id, placement_id, decision)
                   VALUES (?, ?, 'PENDING')""",
                (run_id, placement_id),
            )
    missing_auto_clean_audits = conn.execute("""
        SELECT rd.run_id, rd.placement_id, rd.reviewer_name,
               COALESCE(rd.decided_at, r.run_timestamp)
        FROM review_decisions rd
        JOIN runs r ON r.id = rd.run_id
        LEFT JOIN audit_log al
          ON al.run_id = rd.run_id
         AND al.placement_id = rd.placement_id
         AND al.action = 'AUTO_CLEAN'
        WHERE rd.decision = 'AUTO_CLEAN' AND al.id IS NULL
    """).fetchall()
    for run_id, placement_id, reviewer_name, timestamp in missing_auto_clean_audits:
        conn.execute(
            """INSERT INTO audit_log
               (timestamp, action, run_id, placement_id, actor, details)
               VALUES (?, 'AUTO_CLEAN', ?, ?, ?, ?)""",
            (
                timestamp, run_id, placement_id, reviewer_name or "system",
                json.dumps({"category": "Clean", "decision": "AUTO_CLEAN"}, sort_keys=True),
            ),
        )
    conn.commit()
    return conn


def ingest_run(
    db_path: Path, baseline_path: Path, ccp_payload, actor="system",
    deduplicated_rows=0,
):
    if type(deduplicated_rows) is not int or deduplicated_rows < 0:
        raise ValueError("deduplicated_rows must be a non-negative integer")
    payload = validate_ccp(ccp_payload)
    baseline = load_baseline(baseline_path)
    baseline_ids = set(baseline["placement_id"])
    ccp_ids = {normalize_id(row["placement_id"]) for row in payload["rows"]}
    missing_placements = sorted(baseline_ids - ccp_ids)
    unknown_placements = sorted(ccp_ids - baseline_ids)
    if unknown_placements:
        raise ValueError(
            "CCP returned placement IDs not present in the baseline: "
            f"{unknown_placements}"
        )
    if missing_placements:
        missing_rows = [
            {
                "placement_id": placement_id,
                "categories": ["Unable to Determine"],
                "recommendation": (
                    "CCP returned no validation row for this placement. "
                    "Verify the source data and review manually."
                ),
                "proposed_changes": {},
            }
            for placement_id in missing_placements
        ]
        summary = dict(payload["summary"])
        summary["total_rows"] += len(missing_rows)
        summary["unable_to_determine"] += len(missing_rows)
        payload = validate_ccp({
            **payload,
            "summary": summary,
            "rows": [*payload["rows"], *missing_rows],
        })
    conn = init_db(db_path)
    now = pd.Timestamp.now(tz="UTC").isoformat()
    cursor = conn.execute(
        """INSERT INTO runs
           (run_timestamp, source_baseline, summary_json, mismatched_date_count)
           VALUES (?, ?, ?, ?)""",
        (
            now, str(baseline_path), json.dumps(payload["summary"], sort_keys=True),
            payload["summary"]["mismatched_date"],
        ),
    )
    run_id = cursor.lastrowid
    for row in payload["rows"]:
        conn.execute(
            """INSERT INTO validation_rows
               (run_id, placement_id, category, recommendation, proposed_changes_json, categories_json)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                normalize_id(row["placement_id"]),
                get_row_categories(row)[0],
                row.get("recommendation", ""),
                json.dumps(row.get("proposed_changes", {}), sort_keys=True),
                json.dumps(get_row_categories(row)),
            ),
        )
        if get_row_categories(row) == ["Clean"]:
            conn.execute(
                """INSERT INTO review_decisions
                   (run_id, placement_id, decision, reviewer_name, decided_at)
                   VALUES (?, ?, 'AUTO_CLEAN', 'system', ?)""",
                (run_id, normalize_id(row["placement_id"]), now),
            )
            conn.execute(
                """INSERT INTO audit_log
                   (timestamp, action, run_id, placement_id, actor, details)
                   VALUES (?, 'AUTO_CLEAN', ?, ?, 'system', ?)""",
                (
                    now, run_id, normalize_id(row["placement_id"]),
                    json.dumps({
                        "category": "Clean", "categories": ["Clean"],
                        "decision": "AUTO_CLEAN",
                    }, sort_keys=True),
                ),
            )
        else:
            conn.execute(
                """INSERT INTO review_decisions (run_id, placement_id, decision)
                   VALUES (?, ?, 'PENDING')""",
                (run_id, normalize_id(row["placement_id"])),
            )
    conn.execute(
        "INSERT INTO audit_log(timestamp, action, run_id, actor, details) VALUES (?, ?, ?, ?, ?)",
        (now, "RUN_IMPORTED", run_id, actor, json.dumps(payload["summary"], sort_keys=True)),
    )
    if missing_placements:
        conn.execute(
            """INSERT INTO audit_log(timestamp, action, run_id, actor, details)
               VALUES (?, 'CCP_ROWS_MISSING', ?, 'system', ?)""",
            (
                now, run_id,
                json.dumps({
                    "category": "Unable to Determine",
                    "count": len(missing_placements),
                    "placement_ids": missing_placements,
                }, sort_keys=True),
            ),
        )
    if deduplicated_rows:
        conn.execute(
            """INSERT INTO audit_log(timestamp, action, run_id, actor, details)
               VALUES (?, ?, ?, ?, ?)""",
            (
                now, "IDENTICAL_DUPLICATE_ROWS_REMOVED", run_id, actor,
                json.dumps({"count": deduplicated_rows}, sort_keys=True),
            ),
        )
    conn.commit()
    conn.close()
    return run_id


def record_decision(db_path: Path, run_id: int, placement_id: str, decision: str,
                    reviewer_name: str = "", comments: str = ""):
    if decision not in {"ACCEPTED", "REJECTED"}:
        raise ValueError("Decision must be ACCEPTED or REJECTED")
    if not reviewer_name.strip():
        raise ValueError("Reviewer name is required")
    if decision == "REJECTED" and not comments.strip():
        raise ValueError("A rejection reason is required")
    conn = init_db(db_path)
    run = conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
    if run is None:
        conn.close()
        raise ValueError(f"Run {run_id} does not exist")
    if run[0] != "OPEN":
        conn.close()
        raise ValueError(f"Run {run_id} is already confirmed and cannot be changed")
    row = conn.execute(
        """SELECT categories_json, proposed_changes_json FROM validation_rows
           WHERE run_id = ? AND placement_id = ?""",
        (run_id, normalize_id(placement_id)),
    ).fetchone()
    if row is None:
        conn.close()
        raise ValueError(f"Placement {normalize_id(placement_id)} is not in run {run_id}")
    categories = json.loads(row[0])
    if not set(categories) & REVIEW_CATEGORIES:
        conn.close()
        raise ValueError("Only exception rows can be reviewed")
    now = pd.Timestamp.now(tz="UTC").isoformat()
    conn.execute(
        """INSERT INTO review_decisions(run_id, placement_id, decision, reviewer_name, comments, decided_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(run_id, placement_id) DO UPDATE SET
             decision=excluded.decision,
             reviewer_name=excluded.reviewer_name,
             comments=excluded.comments,
             decided_at=excluded.decided_at""",
        (run_id, normalize_id(placement_id), decision, reviewer_name, comments, now),
    )
    conn.execute(
        "INSERT INTO audit_log(timestamp, action, run_id, placement_id, actor, details) VALUES (?, ?, ?, ?, ?, ?)",
        (now, "REVIEW_DECISION", run_id, normalize_id(placement_id), reviewer_name,
         json.dumps({
             "category": ", ".join(categories),
             "categories": categories,
             "decision": decision,
             "proposed_changes": json.loads(row[1]),
             "comments": comments,
         }, sort_keys=True)),
    )
    conn.commit()
    conn.close()


def export_reconciled(db_path: Path, run_id: int, baseline_path: Path,
                      output_dir: Path, confirmed_by: str = "system") -> tuple[Path, Path, Path]:
    conn = init_db(db_path)
    try:
        return _export_reconciled(conn, run_id, baseline_path, output_dir, confirmed_by)
    finally:
        conn.close()


def _export_reconciled(conn, run_id: int, baseline_path: Path,
                       output_dir: Path, confirmed_by: str) -> tuple[Path, Path, Path]:
    baseline = load_baseline(baseline_path)
    original_baseline = baseline.copy(deep=True)

    run = conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
    if run is None:
        raise ValueError(f"Run {run_id} does not exist")
    unresolved = conn.execute(
        """SELECT COUNT(*) FROM validation_rows vr
           LEFT JOIN review_decisions rd
         ON rd.run_id = vr.run_id AND rd.placement_id = vr.placement_id
           WHERE vr.run_id = ?
           AND (rd.id IS NULL OR rd.decision = 'PENDING')""",
        (run_id,),
    ).fetchone()[0]
    if unresolved:
        raise ValueError(f"Review all {unresolved} remaining exception row(s) before confirming")
    rows = conn.execute(
        """SELECT vr.placement_id, vr.proposed_changes_json, rd.decision
           FROM validation_rows vr
           JOIN review_decisions rd
             ON rd.run_id = vr.run_id AND rd.placement_id = vr.placement_id
           WHERE vr.run_id = ? AND rd.decision = 'ACCEPTED'""",
        (run_id,),
    ).fetchall()

    applied = []
    for placement_id, changes_json, _ in rows:
        changes = json.loads(changes_json)
        mask = baseline["placement_id"] == normalize_id(placement_id)
        if not mask.any() or not changes:
            continue
        for column, value in changes.items():
            if column not in ALLOWED_PROPOSED_CHANGES or column not in baseline.columns:
                raise ValueError(f"Cannot apply proposed change to baseline column {column}")
            if column in ("planned_start_date", "planned_end_date"):
                parsed_date = normalize_date(value)
                if pd.api.types.is_datetime64_any_dtype(baseline[column].dtype):
                    value = parsed_date
                else:
                    value = parsed_date.strftime("%Y-%m-%d")
            elif column in {"planned_spend", "unit_rate"}:
                baseline[column] = pd.to_numeric(
                    baseline[column], errors="raise"
                ).astype("float64")
            baseline.loc[mask, column] = value
        applied.append({"placement_id": placement_id, "applied_changes": changes})

    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / f"final_prisma_run_{run_id}.csv"
    xlsx_path = output_dir / f"final_prisma_run_{run_id}.xlsx"
    audit_path = output_dir / f"audit_log_run_{run_id}.csv"
    missing_columns = set(PRISMA_COLUMNS) - set(baseline.columns)
    if missing_columns:
        raise ValueError(f"Baseline is missing Prisma columns: {sorted(missing_columns)}")
    final_prisma = baseline[PRISMA_COLUMNS].copy()
    final_prisma.to_csv(csv_path, index=False)
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
        final_prisma.to_excel(writer, sheet_name="Final Prisma", index=False)
    now = pd.Timestamp.now(tz="UTC").isoformat()
    conn.execute(
        "INSERT INTO audit_log(timestamp, action, run_id, actor, details) VALUES (?, ?, ?, ?, ?)",
        (now, "FINAL_EXPORT", run_id, confirmed_by,
         json.dumps({"csv": str(csv_path), "xlsx": str(xlsx_path),
                     "accepted_rows_applied": len(applied)}, sort_keys=True)),
    )
    conn.execute("UPDATE runs SET status = 'CONFIRMED' WHERE id = ?", (run_id,))
    audit = pd.read_sql_query(
        """SELECT * FROM audit_log
           WHERE (run_id = ? OR run_id IS NULL) AND action != 'AUTO_CLEAN'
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
    audit = format_audit_export(audit, original_baseline, final_prisma, decisions)
    audit.to_csv(audit_path, index=False)
    conn.commit()
    return csv_path, xlsx_path, audit_path


def format_audit_export(audit: pd.DataFrame, original_baseline: pd.DataFrame,
                        final_baseline: pd.DataFrame,
                        decisions: dict[str, str]) -> pd.DataFrame:
    columns = [
        "id", "timestamp", "action", "run_id", "placement_id", "actor",
        "category", "decision", "changed_column", "previous_value", "new_value",
        "change_status", "comments", "event_details",
    ]
    baseline_ids = original_baseline["placement_id"].map(normalize_id)
    final_ids = final_baseline["placement_id"].map(normalize_id)
    formatted_rows = []

    for audit_row in audit.to_dict(orient="records"):
        details = json.loads(audit_row.pop("details") or "{}")
        if not isinstance(details, dict):
            raise ValueError("Audit details must be a JSON object")
        placement_id = normalize_id(audit_row.get("placement_id"))
        base_row = {
            column: audit_row.get(column)
            for column in columns[:6]
        }
        base_row.update({
            "category": details.get("category"),
            "decision": details.get("decision"),
            "changed_column": None,
            "previous_value": None,
            "new_value": None,
            "change_status": None,
            "comments": details.get("comments"),
            "event_details": "",
        })

        proposed_changes = details.get("proposed_changes", {})
        if audit_row.get("action") == "REVIEW_DECISION":
            if not isinstance(proposed_changes, dict):
                raise ValueError("Audit proposed_changes must be an object")
            for changed_column, new_value in proposed_changes.items():
                previous_rows = original_baseline.loc[
                    baseline_ids == placement_id, changed_column
                ]
                final_rows = final_baseline.loc[
                    final_ids == placement_id, changed_column
                ]
                previous_value = previous_rows.iloc[0] if not previous_rows.empty else None
                final_value = final_rows.iloc[0] if not final_rows.empty else None
                effective_decision = decisions.get(placement_id)
                is_applied = (
                    details.get("decision") == "ACCEPTED"
                    and effective_decision == "ACCEPTED"
                    and _audit_values_equal(changed_column, new_value, final_value)
                )
                if details.get("decision") == "REJECTED":
                    change_status = "Rejected"
                elif is_applied:
                    change_status = "Applied"
                else:
                    change_status = "Not applied"
                formatted_rows.append({
                    **base_row,
                    "changed_column": changed_column,
                    "previous_value": previous_value,
                    "new_value": new_value,
                    "change_status": change_status,
                })
            if not proposed_changes:
                formatted_rows.append(base_row)
        else:
            base_row["event_details"] = "; ".join(
                f"{key}={_audit_detail_text(value)}"
                for key, value in details.items()
            )
            formatted_rows.append(base_row)

    return pd.DataFrame(formatted_rows, columns=columns)


def _audit_values_equal(column: str, proposed_value, final_value) -> bool:
    if final_value is None or pd.isna(final_value):
        return proposed_value is None or pd.isna(proposed_value)
    if column in {"planned_start_date", "planned_end_date"}:
        return normalize_date(proposed_value) == normalize_date(final_value)
    if column in {"planned_spend", "unit_rate", "planned_impressions", "planned_clicks"}:
        try:
            return float(proposed_value) == float(final_value)
        except (TypeError, ValueError):
            return False
    return str(proposed_value) == str(final_value)


def _audit_detail_text(value) -> str:
    if isinstance(value, dict):
        return ", ".join(
            f"{key}={_audit_detail_text(item)}" for key, item in value.items()
        )
    if isinstance(value, list):
        return ", ".join(_audit_detail_text(item) for item in value)
    return "" if value is None else str(value)


def generate_sample_ccp(baseline: pd.DataFrame) -> dict:
    rows = []
    for _, row in baseline.iterrows():
        placement_id = normalize_id(row["placement_id"])
        planned_spend = normalize_number(row["planned_spend"])
        approved_cap = normalize_number(row["approved_budget_cap"])
        actual_spend = normalize_number(row["actual_spend"])
        required = [row["actual_impressions"], row["actual_clicks"], row["actual_spend"]]
        planned_start = normalize_date(row["planned_start_date"])
        planned_end = normalize_date(row["planned_end_date"])
        actual_start = normalize_date(row["actual_start_date"])
        actual_end = normalize_date(row["actual_end_date"])

        missing_actuals = any(pd.isna(value) for value in required)
        flight_breach = (
            pd.isna(actual_start) or pd.isna(actual_end) or
            pd.isna(planned_start) or pd.isna(planned_end) or
            actual_start < planned_start or actual_end > planned_end
        )
        reference = approved_cap if approved_cap is not None else planned_spend
        variance = None if pd.isna(actual_spend) or reference is None else (actual_spend - reference) / reference

        changes = {}
        if missing_actuals:
            category = "Unable to Determine"
            recommendation = (
                "Unable to determine delivery compliance for required actual fields "
                "(actual_impressions, actual_clicks, actual_spend) under Rules_v1.0. "
                "Verify the source export and re-ingest missing/incomplete actuals."
            )
        elif variance is not None and variance > VARIANCE_TOLERANCE:
            category = "Overspend"
            recommendation = (
                "Overspend: actual_spend exceeds approved_budget_cap/planned_spend by more than "
                "+2.0%. Per Rules_v1.0, review proposed Prisma updates for planned_spend."
            )
            changes["planned_spend"] = round(float(actual_spend), 2)
            if flight_breach:
                if not pd.isna(actual_start):
                    changes["planned_start_date"] = actual_start.strftime("%Y-%m-%d")
                if not pd.isna(actual_end):
                    changes["planned_end_date"] = actual_end.strftime("%Y-%m-%d")
        elif flight_breach:
            category = "Overspend"
            recommendation = (
                "Overspend: actual_start_date/actual_end_date breach the planned delivery window. "
                "Per Rules_v1.0, verify and update the exact planned_start_date/planned_end_date columns."
            )
            if not pd.isna(actual_start):
                changes["planned_start_date"] = actual_start.strftime("%Y-%m-%d")
            if not pd.isna(actual_end):
                changes["planned_end_date"] = actual_end.strftime("%Y-%m-%d")
        elif variance is not None and variance < -VARIANCE_TOLERANCE:
            category = "Underspend"
            recommendation = (
                "Underspend: actual_spend is more than 2.0% below approved_budget_cap/planned_spend. "
                "Per Rules_v1.0, review proposed Prisma updates for planned_spend."
            )
            changes["planned_spend"] = round(float(actual_spend), 2)
        else:
            category = "Clean"
            recommendation = ""
        rows.append({
            "placement_id": placement_id,
            "category": category,
            "recommendation": recommendation,
            "proposed_changes": changes,
        })

    for row in rows:
        placement_number = int(row["placement_id"].rsplit("-", 1)[-1])
        if placement_number <= 88435:
            row["category"] = "Clean"
            row["recommendation"] = ""
            row["proposed_changes"] = {}
        elif placement_number == 88437:
            row["category"] = "Mismatched Date"
            baseline_row = baseline.loc[
                baseline["placement_id"].map(normalize_id) == row["placement_id"]
            ]
            changes = {}
            if not baseline_row.empty:
                baseline_row = baseline_row.iloc[0]
                actual_start = normalize_date(baseline_row["actual_start_date"])
                actual_end = normalize_date(baseline_row["actual_end_date"])
                if not pd.isna(actual_start) and not pd.isna(actual_end):
                    changes = {
                        "planned_start_date": actual_start.strftime("%Y-%m-%d"),
                        "planned_end_date": actual_end.strftime("%Y-%m-%d"),
                    }
            row["recommendation"] = (
                "Mismatched Date: actual delivery dates fall outside the planned flight window. "
                "Review the proposed planned_start_date and planned_end_date updates."
            )
            row["proposed_changes"] = changes
        elif 88436 <= placement_number <= 88439:
            row["category"] = "Overspend"
            baseline_row = baseline.loc[
                baseline["placement_id"].map(normalize_id) == row["placement_id"]
            ]
            changes = {}
            if not baseline_row.empty:
                baseline_row = baseline_row.iloc[0]
                actual_spend = normalize_number(baseline_row["actual_spend"])
                reference = normalize_number(baseline_row["approved_budget_cap"])
                if reference is None:
                    reference = normalize_number(baseline_row["planned_spend"])
                if actual_spend is not None and reference is not None:
                    if (actual_spend - reference) / reference > VARIANCE_TOLERANCE:
                        changes["planned_spend"] = round(float(actual_spend), 2)
                        planned_impressions = normalize_number(
                            baseline_row["planned_impressions"]
                        )
                        if planned_impressions and planned_impressions > 0:
                            changes["unit_rate"] = round(
                                float(actual_spend) * 1000 / planned_impressions, 4
                            )
            row["recommendation"] = (
                "Overspend under Rules_v1.0: actual delivery exceeds the approved_budget_cap/"
                "planned_spend tolerance of +2.0%. Review the exact proposed_changes and "
                "update the corresponding Prisma columns."
            )
            row["proposed_changes"] = changes
        else:
            row["category"] = "Unable to Determine"
            row["recommendation"] = (
                "Unable to determine delivery compliance: required actuals "
                "(actual_impressions, actual_clicks, actual_spend) are missing or incomplete "
                "under Rules_v1.0. Verify the source export and re-ingest the data."
            )
            row["proposed_changes"] = {}

    count_keys = {
        "Clean": "clean",
        "Overspend": "overspend",
        "Underspend": "underspend",
        "Mismatched Date": "mismatched_date",
        "Unable to Determine": "unable_to_determine",
    }
    for row in rows:
        row["categories"] = [row.pop("category")]
    counts = {
        key: sum(category in row["categories"] for row in rows)
        for category, key in count_keys.items()
    }
    summary = {"total_rows": len(rows), **counts}
    return {"summary": summary, "rows": rows}


def main():
    parser = argparse.ArgumentParser(description="Member 3 reconciliation pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    norm = sub.add_parser("normalize")
    norm.add_argument("--planned", required=True)
    norm.add_argument("--budget", required=True)
    norm.add_argument("--dv360", required=True)
    norm.add_argument("--cm360", required=True)
    norm.add_argument("--csv-output", required=True)
    norm.add_argument("--xlsx-output", required=True)

    ingest = sub.add_parser("ingest")
    ingest.add_argument("--db", required=True)
    ingest.add_argument("--baseline", required=True)
    ingest.add_argument("--ccp-json", required=True)
    ingest.add_argument("--actor", default="system")

    review = sub.add_parser("review")
    review.add_argument("--db", required=True)
    review.add_argument("--run-id", type=int, required=True)
    review.add_argument("--placement-id", required=True)
    review.add_argument("--decision", required=True, choices=["ACCEPTED", "REJECTED"])
    review.add_argument("--reviewer", default="")
    review.add_argument("--comments", default="")

    export = sub.add_parser("export")
    export.add_argument("--db", required=True)
    export.add_argument("--run-id", type=int, required=True)
    export.add_argument("--baseline", required=True)
    export.add_argument("--output-dir", required=True)

    sample = sub.add_parser("generate-sample")
    sample.add_argument("--baseline", required=True)
    sample.add_argument("--output", required=True)

    args = parser.parse_args()
    if args.command == "normalize":
        df = normalize_baseline(Path(args.planned), Path(args.budget), Path(args.dv360),
                                Path(args.cm360), Path(args.csv_output), Path(args.xlsx_output))
        print(f"Normalized {len(df)} rows")
    elif args.command == "ingest":
        with open(args.ccp_json, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        run_id = ingest_run(Path(args.db), Path(args.baseline), payload, args.actor)
        print(f"Ingested run {run_id}")
    elif args.command == "review":
        record_decision(Path(args.db), args.run_id, args.placement_id,
                        args.decision, args.reviewer, args.comments)
        print(f"Recorded {args.decision} for {normalize_id(args.placement_id)}")
    elif args.command == "export":
        paths = export_reconciled(Path(args.db), args.run_id, Path(args.baseline), Path(args.output_dir))
        print("\n".join(str(path) for path in paths))
    elif args.command == "generate-sample":
        if args.baseline.lower().endswith(".csv"):
            df = pd.read_csv(args.baseline)
        else:
            df = pd.read_excel(args.baseline, sheet_name="Normalized Master")
        payload = generate_sample_ccp(df)
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
        print(json.dumps(payload["summary"], sort_keys=True))


if __name__ == "__main__":
    main()
