#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, unquote, urlparse

psycopg = None
sql = None
dict_row = None
psycopg2 = None
psycopg2_extras = None
DRIVER_IMPORT_ERROR: ModuleNotFoundError | None = None

try:
    import psycopg as _psycopg
    from psycopg import sql as _sql
    from psycopg.rows import dict_row as _dict_row

    psycopg = _psycopg
    sql = _sql
    dict_row = _dict_row
except ModuleNotFoundError as exc:
    try:
        import psycopg2 as _psycopg2  # type: ignore
        import psycopg2.extras as _psycopg2_extras  # type: ignore

        psycopg2 = _psycopg2
        psycopg2_extras = _psycopg2_extras
    except ModuleNotFoundError as fallback_exc:
        DRIVER_IMPORT_ERROR = fallback_exc


TABLE_VIEW = "t_bi_view"
TABLE_VIEW_COL = "t_bi_view_col"
TABLE_MODULE = "t_bi_module"
TABLE_MODULE_COL = "t_bi_module_col"


class MigrationError(RuntimeError):
    pass


def ensure_driver() -> None:
    if psycopg is None and psycopg2 is None:
        raise MigrationError(
            "Missing PostgreSQL driver. Install one with: "
            "python -m pip install \"psycopg[binary]\""
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Export one SCDEAP t_bi_view configuration and generate target INSERT SQL "
            "with t_bi_view_col.module_id and column_id remapped by target names."
        )
    )
    parser.add_argument("--source-jdbc", default=os.getenv("SCDEAP_SOURCE_JDBC"))
    parser.add_argument("--target-jdbc", default=os.getenv("SCDEAP_TARGET_JDBC"))
    parser.add_argument("--view-no", required=True)
    parser.add_argument("--output-dir", default=None)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument(
        "--source-only",
        action="store_true",
        help="Only export the four related source tables; skip target ID lookup and target INSERT SQL generation.",
    )
    return parser.parse_args()


def parse_pg_url(raw_url: str) -> tuple[dict[str, Any], str, str]:
    if not raw_url:
        raise MigrationError("Database URL is empty.")

    url = raw_url[5:] if raw_url.startswith("jdbc:") else raw_url
    parsed = urlparse(url)
    if parsed.scheme not in {"postgresql", "postgres"}:
        raise MigrationError(f"Unsupported database URL scheme: {parsed.scheme}")
    if parsed.fragment and parsed.query:
        # JDBC URLs from internal docs sometimes contain an unescaped '#'
        # in the password. PostgreSQL URLs do not use fragments here, so
        # treat it as part of the query string instead of silently dropping it.
        parsed = parsed._replace(query=f"{parsed.query}#{parsed.fragment}", fragment="")

    params = {k: v[-1] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
    schema = params.pop("currentSchema", "public") or "public"

    user = params.pop("user", None)
    password = params.pop("password", None)
    kwargs: dict[str, Any] = {
        "host": parsed.hostname,
        "port": parsed.port or 5432,
        "dbname": unquote(parsed.path.lstrip("/")),
        "user": user,
        "password": password,
    }

    for key in ("sslmode", "connect_timeout", "application_name"):
        if key in params:
            kwargs[key] = params[key]

    if psycopg is not None:
        kwargs["options"] = f"-c search_path={schema_expr(schema)}"

    label = f"{parsed.hostname}:{parsed.port or 5432}/{unquote(parsed.path.lstrip('/'))}?currentSchema={schema}"
    return kwargs, schema, label


def schema_expr(schema: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema):
        return schema
    return '"' + schema.replace('"', '""') + '"'


def connect(raw_url: str):
    kwargs, schema, label = parse_pg_url(raw_url)
    if psycopg is not None:
        conn = psycopg.connect(**kwargs, row_factory=dict_row)
        return conn, schema, label

    kwargs.pop("options", None)
    conn = psycopg2.connect(**kwargs)  # type: ignore[name-defined]
    with conn.cursor() as cur:
        cur.execute(f"set search_path to {schema_expr(schema)}")
    return conn, schema, label


def ident(conn: Any, *parts: str) -> str:
    if psycopg is not None:
        return sql.Identifier(*parts).as_string(conn)
    return ".".join(psycopg2.extensions.quote_ident(p, conn) for p in parts)


def literal(conn: Any, value: Any) -> str:
    if psycopg is not None:
        return sql.Literal(value).as_string(conn)

    with conn.cursor() as cur:
        cur.execute("select quote_nullable(%s)", (value,))
        return cur.fetchone()[0]


def execute(conn: Any, query: Any, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    if psycopg is not None:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return list(cur.fetchall())

    with conn.cursor(cursor_factory=psycopg2_extras.RealDictCursor) as cur:
        cur.execute(query, params)
        return [dict(row) for row in cur.fetchall()]


def table_columns(conn: Any, schema: str, table: str) -> list[str]:
    rows = execute(
        conn,
        """
        select column_name
        from information_schema.columns
        where table_schema = %s and table_name = %s
        order by ordinal_position
        """,
        (schema, table),
    )
    columns = [row["column_name"] for row in rows]
    if not columns:
        raise MigrationError(f"Table not found or has no columns: {schema}.{table}")
    return columns


def require_columns(table: str, columns: Iterable[str], required: Iterable[str]) -> None:
    column_set = set(columns)
    missing = [name for name in required if name not in column_set]
    if missing:
        raise MigrationError(f"{table} is missing required columns: {', '.join(missing)}")


def select_by_equal(
    conn: Any,
    schema: str,
    table: str,
    columns: list[str],
    column: str,
    value: Any,
    order_by: str | None = None,
) -> list[dict[str, Any]]:
    cols = ", ".join(ident(conn, c) for c in columns)
    order_sql = f" order by {ident(conn, order_by)}" if order_by else ""
    query = f"select {cols} from {ident(conn, schema, table)} where {ident(conn, column)} = %s{order_sql}"
    return execute(conn, query, (value,))


def select_by_ids(
    conn: Any,
    schema: str,
    table: str,
    columns: list[str],
    id_column: str,
    ids: list[Any],
) -> list[dict[str, Any]]:
    if not ids:
        return []

    cols = ", ".join(ident(conn, c) for c in columns)
    id_expr = ident(conn, id_column)
    placeholders = ", ".join(["%s"] * len(ids))
    query = (
        f"select {cols} from {ident(conn, schema, table)} "
        f"where {id_expr} in ({placeholders}) order by {id_expr}"
    )
    return execute(conn, query, tuple(ids))


def insert_sql(conn: Any, schema: str, table: str, columns: list[str], row: dict[str, Any]) -> str:
    col_sql = ", ".join(ident(conn, c) for c in columns)
    val_sql = ", ".join(literal(conn, row.get(c)) for c in columns)
    return f"insert into {ident(conn, schema, table)} ({col_sql}) values ({val_sql});"


def distinct_non_null(rows: Iterable[dict[str, Any]], key: str) -> list[Any]:
    seen: set[Any] = set()
    values: list[Any] = []
    for row in rows:
        value = row.get(key)
        if value is None or value in seen:
            continue
        seen.add(value)
        values.append(value)
    return values


def one_row(rows: list[dict[str, Any]], message: str) -> dict[str, Any]:
    if len(rows) != 1:
        raise MigrationError(f"{message}: expected 1 row, got {len(rows)}")
    return rows[0]


def lookup_target_id_by_name(
    target_conn: Any,
    target_schema: str,
    table: str,
    target_columns: list[str],
    name: str,
    source_row: dict[str, Any],
    mapped_module_ids: dict[Any, Any],
    report_notes: list[str],
) -> Any:
    def choose(rows: list[dict[str, Any]], match_kind: str) -> Any | None:
        if len(rows) == 1:
            if match_kind != "exact name":
                report_notes.append(f"Target {table} used {match_kind} for source name {name!r}: id {rows[0]['id']}.")
            return rows[0]["id"]

        if table == TABLE_MODULE_COL and source_row.get("module_id") is not None and rows and "module_id" in rows[0]:
            target_module_id = mapped_module_ids.get(source_row["module_id"])
            if target_module_id is not None:
                narrowed = [row for row in rows if row.get("module_id") == target_module_id]
                if len(narrowed) == 1:
                    report_notes.append(
                        f"Column name {name!r} had {len(rows)} target matches by {match_kind}; "
                        f"used mapped module_id {target_module_id} to choose id {narrowed[0]['id']}."
                    )
                    return narrowed[0]["id"]
        return None

    query = (
        f"select * from {ident(target_conn, target_schema, table)} "
        f"where {ident(target_conn, 'name')} = %s order by {ident(target_conn, 'id')}"
    )
    rows = execute(target_conn, query, (name,))
    selected = choose(rows, "exact name")
    if selected is not None:
        return selected

    if len(rows) == 0 and table == TABLE_MODULE and "data_source" in target_columns and source_row.get("data_source"):
        data_source = source_row["data_source"]
        query = (
            f"select * from {ident(target_conn, target_schema, table)} "
            f"where {ident(target_conn, 'data_source')} = %s order by {ident(target_conn, 'id')}"
        )
        rows = execute(target_conn, query, (data_source,))
        selected = choose(rows, f"data_source {data_source!r}")
        if selected is not None:
            return selected

    if len(rows) == 0:
        query = (
            f"select * from {ident(target_conn, target_schema, table)} "
            f"where lower({ident(target_conn, 'name')}) = lower(%s) order by {ident(target_conn, 'id')}"
        )
        rows = execute(target_conn, query, (name,))
        selected = choose(rows, "case-insensitive name")
        if selected is not None:
            return selected

    if len(rows) == 0:
        raise MigrationError(f"Target {table} has no row with name = {name!r}")

    ids = ", ".join(str(row.get("id")) for row in rows)
    raise MigrationError(f"Target {table} has {len(rows)} rows with name = {name!r}; ids: {ids}")


def rows_to_markdown_table(headers: list[str], rows: list[list[Any]]) -> str:
    def cell(value: Any) -> str:
        text = "" if value is None else str(value)
        return text.replace("|", "\\|").replace("\n", " ")

    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(cell(value) for value in row) + " |")
    return "\n".join(lines)


def write_sql_file(path: Path, header: list[str], statements: list[str]) -> None:
    path.write_text(
        "\n".join(header + [""] + statements) + "\n",
        encoding="utf-8",
    )


def ensure_output_dir(path: Path, overwrite: bool) -> None:
    if path.exists() and any(path.iterdir()) and not overwrite:
        raise MigrationError(f"Output directory is not empty: {path}. Use --overwrite to replace files.")
    path.mkdir(parents=True, exist_ok=True)


def target_existing_ids(
    conn: Any,
    schema: str,
    table: str,
    id_column: str,
    ids: list[Any],
) -> list[Any]:
    rows = select_by_ids(conn, schema, table, [id_column], id_column, ids)
    return [row[id_column] for row in rows]


def new_scdeap_id() -> str:
    return uuid.uuid4().hex


def set_audit_timestamps(row: dict[str, Any], timestamp: dt.datetime) -> None:
    for column in ("create_date", "update_date"):
        if column in row:
            row[column] = timestamp


def main() -> int:
    args = parse_args()
    ensure_driver()
    if not args.source_jdbc:
        raise MigrationError("Missing --source-jdbc or SCDEAP_SOURCE_JDBC.")
    if not args.target_jdbc and not args.source_only:
        raise MigrationError("Missing --target-jdbc or SCDEAP_TARGET_JDBC.")

    safe_view_no = re.sub(r"[^A-Za-z0-9_.-]+", "_", args.view_no)
    output_dir = Path(args.output_dir or Path("db_migration_output") / safe_view_no)
    ensure_output_dir(output_dir, args.overwrite)

    source_conn, source_schema, source_label = connect(args.source_jdbc)
    target_conn = None

    try:
        source_columns = {
            TABLE_VIEW: table_columns(source_conn, source_schema, TABLE_VIEW),
            TABLE_VIEW_COL: table_columns(source_conn, source_schema, TABLE_VIEW_COL),
            TABLE_MODULE: table_columns(source_conn, source_schema, TABLE_MODULE),
            TABLE_MODULE_COL: table_columns(source_conn, source_schema, TABLE_MODULE_COL),
        }

        require_columns(TABLE_VIEW, source_columns[TABLE_VIEW], ["id", "no"])
        require_columns(TABLE_VIEW_COL, source_columns[TABLE_VIEW_COL], ["id", "view_id", "module_id", "column_id"])
        require_columns(TABLE_MODULE, source_columns[TABLE_MODULE], ["id", "name"])
        require_columns(TABLE_MODULE_COL, source_columns[TABLE_MODULE_COL], ["id", "name"])

        view_rows = select_by_equal(
            source_conn,
            source_schema,
            TABLE_VIEW,
            source_columns[TABLE_VIEW],
            "no",
            args.view_no,
        )
        view_row = one_row(view_rows, f"Source {TABLE_VIEW}.no = {args.view_no!r}")

        view_col_rows = select_by_equal(
            source_conn,
            source_schema,
            TABLE_VIEW_COL,
            source_columns[TABLE_VIEW_COL],
            "view_id",
            view_row["id"],
            "id",
        )
        module_ids = distinct_non_null(view_col_rows, "module_id")
        column_ids = distinct_non_null(view_col_rows, "column_id")

        module_rows = select_by_ids(
            source_conn,
            source_schema,
            TABLE_MODULE,
            source_columns[TABLE_MODULE],
            "id",
            module_ids,
        )
        module_col_rows = select_by_ids(
            source_conn,
            source_schema,
            TABLE_MODULE_COL,
            source_columns[TABLE_MODULE_COL],
            "id",
            column_ids,
        )

        modules_by_id = {row["id"]: row for row in module_rows}
        module_cols_by_id = {row["id"]: row for row in module_col_rows}
        missing_modules = [value for value in module_ids if value not in modules_by_id]
        missing_columns = [value for value in column_ids if value not in module_cols_by_id]
        if missing_modules:
            raise MigrationError(f"Source modules not found by id: {missing_modules}")
        if missing_columns:
            raise MigrationError(f"Source module columns not found by id: {missing_columns}")

        generated_at = dt.datetime.now().isoformat(timespec="seconds")
        source_header = [
            "-- Raw source snapshot for SCDEAP BI view migration.",
            f"-- Generated at: {generated_at}",
            f"-- Source: {source_label}",
            f"-- View no: {args.view_no}",
            "-- Do not run this file against the target database without remapping IDs.",
        ]
        source_statements: list[str] = []
        for table, rows in (
            (TABLE_MODULE, module_rows),
            (TABLE_MODULE_COL, module_col_rows),
            (TABLE_VIEW, [view_row]),
            (TABLE_VIEW_COL, view_col_rows),
        ):
            source_statements.append(f"-- {table}: {len(rows)} row(s)")
            source_statements.extend(
                insert_sql(source_conn, source_schema, table, source_columns[table], row)
                for row in rows
            )
            source_statements.append("")
        write_sql_file(output_dir / "source_data.sql", source_header, source_statements)

        if args.source_only:
            report_lines = [
                "# SCDEAP BI View Source Export Report",
                "",
                f"- Generated at: {generated_at}",
                f"- Source: `{source_label}`",
                "- Target: not connected (`--source-only`)",
                f"- View no: `{args.view_no}`",
                f"- Source view id: `{view_row['id']}`",
                "",
                "## Row Counts",
                "",
                rows_to_markdown_table(
                    ["table", "rows"],
                    [
                        [TABLE_VIEW, 1],
                        [TABLE_VIEW_COL, len(view_col_rows)],
                        [TABLE_MODULE, len(module_rows)],
                        [TABLE_MODULE_COL, len(module_col_rows)],
                    ],
                ),
                "",
                "## Warnings",
                "",
                "- Target ID mapping and `target_insert.sql` were not generated because `--source-only` was used.",
            ]
            (output_dir / "mapping_report.md").write_text("\n".join(report_lines) + "\n", encoding="utf-8")
            print(f"Wrote: {output_dir / 'source_data.sql'}")
            print(f"Wrote: {output_dir / 'mapping_report.md'}")
            print("Skipped target_insert.sql because --source-only was used.")
            return 0

        target_conn, target_schema, target_label = connect(args.target_jdbc)
        target_columns = {
            TABLE_VIEW: table_columns(target_conn, target_schema, TABLE_VIEW),
            TABLE_VIEW_COL: table_columns(target_conn, target_schema, TABLE_VIEW_COL),
            TABLE_MODULE: table_columns(target_conn, target_schema, TABLE_MODULE),
            TABLE_MODULE_COL: table_columns(target_conn, target_schema, TABLE_MODULE_COL),
        }

        require_columns(TABLE_MODULE, target_columns[TABLE_MODULE], ["id", "name"])
        require_columns(TABLE_MODULE_COL, target_columns[TABLE_MODULE_COL], ["id", "name"])

        warnings: list[str] = []
        if source_columns[TABLE_VIEW] != target_columns[TABLE_VIEW]:
            warnings.append(f"{TABLE_VIEW} source/target column order differs; generated SQL uses source columns.")
        if source_columns[TABLE_VIEW_COL] != target_columns[TABLE_VIEW_COL]:
            warnings.append(f"{TABLE_VIEW_COL} source/target column order differs; generated SQL uses source columns.")

        notes: list[str] = []
        mapped_module_ids: dict[Any, Any] = {}
        for source_id in module_ids:
            name = modules_by_id[source_id]["name"]
            if name is None:
                raise MigrationError(f"Source {TABLE_MODULE} id {source_id} has null name.")
            mapped_module_ids[source_id] = lookup_target_id_by_name(
                target_conn,
                target_schema,
                TABLE_MODULE,
                target_columns[TABLE_MODULE],
                str(name),
                modules_by_id[source_id],
                mapped_module_ids,
                notes,
            )

        mapped_column_ids: dict[Any, Any] = {}
        for source_id in column_ids:
            source_col = module_cols_by_id[source_id]
            name = source_col["name"]
            if name is None:
                raise MigrationError(f"Source {TABLE_MODULE_COL} id {source_id} has null name.")
            mapped_column_ids[source_id] = lookup_target_id_by_name(
                target_conn,
                target_schema,
                TABLE_MODULE_COL,
                target_columns[TABLE_MODULE_COL],
                str(name),
                source_col,
                mapped_module_ids,
                notes,
            )

        target_view_id = new_scdeap_id()
        target_audit_at = dt.datetime.now()
        target_view_row = dict(view_row)
        target_view_row["id"] = target_view_id
        set_audit_timestamps(target_view_row, target_audit_at)

        remapped_view_col_rows: list[dict[str, Any]] = []
        for row in view_col_rows:
            remapped = dict(row)
            remapped["view_id"] = target_view_id
            set_audit_timestamps(remapped, target_audit_at)
            if remapped.get("module_id") is not None:
                remapped["module_id"] = mapped_module_ids[remapped["module_id"]]
            if remapped.get("column_id") is not None:
                remapped["column_id"] = mapped_column_ids[remapped["column_id"]]
            remapped_view_col_rows.append(remapped)

        target_header = [
            "-- Manual target INSERT SQL for SCDEAP BI view migration.",
            f"-- Generated at: {generated_at}",
            f"-- Target: {target_label}",
            f"-- View no: {args.view_no}",
            f"-- Target generated {TABLE_VIEW}.id: {target_view_id}",
            f"-- Target generated create/update timestamp: {target_audit_at.isoformat(sep=' ', timespec='microseconds')}",
            "-- Review mapping_report.md before executing.",
            "-- Generated by SELECT-only workflow; this file has not been executed.",
            "begin;",
        ]
        target_statements = [
            f"-- {TABLE_VIEW}: 1 row",
            insert_sql(target_conn, target_schema, TABLE_VIEW, source_columns[TABLE_VIEW], target_view_row),
            "",
            f"-- {TABLE_VIEW_COL}: {len(remapped_view_col_rows)} row(s)",
        ]
        target_statements.extend(
            insert_sql(target_conn, target_schema, TABLE_VIEW_COL, source_columns[TABLE_VIEW_COL], row)
            for row in remapped_view_col_rows
        )
        target_statements.extend(["", "commit;"])

        existing_view_no = select_by_equal(
            target_conn,
            target_schema,
            TABLE_VIEW,
            ["id", "no"],
            "no",
            args.view_no,
        )
        existing_view_id = target_existing_ids(
            target_conn,
            target_schema,
            TABLE_VIEW,
            "id",
            [target_view_id],
        )
        existing_view_col_ids = target_existing_ids(
            target_conn,
            target_schema,
            TABLE_VIEW_COL,
            "id",
            distinct_non_null(view_col_rows, "id"),
        )

        if existing_view_no:
            warnings.append(f"Target {TABLE_VIEW} already has no = {args.view_no!r}: ids {[row['id'] for row in existing_view_no]}")
        if existing_view_id:
            warnings.append(f"Target {TABLE_VIEW} already has generated id(s): {existing_view_id}")
        if existing_view_col_ids:
            warnings.append(f"Target {TABLE_VIEW_COL} already has source id(s): {existing_view_col_ids}")

        report_lines = [
            "# SCDEAP BI View Migration Report",
            "",
            f"- Generated at: {generated_at}",
            f"- Source: `{source_label}`",
            f"- Target: `{target_label}`",
            f"- View no: `{args.view_no}`",
            f"- Source view id: `{view_row['id']}`",
            f"- Target generated view id: `{target_view_id}`",
            f"- Target create/update timestamp: `{target_audit_at.isoformat(sep=' ', timespec='microseconds')}`",
            "",
            "## Row Counts",
            "",
            rows_to_markdown_table(
                ["table", "rows"],
                [
                    [TABLE_VIEW, 1],
                    [TABLE_VIEW_COL, len(view_col_rows)],
                    [TABLE_MODULE, len(module_rows)],
                    [TABLE_MODULE_COL, len(module_col_rows)],
                ],
            ),
            "",
            "## Module Mapping",
            "",
            rows_to_markdown_table(
                ["source_module_id", "module_name", "target_module_id"],
                [[source_id, modules_by_id[source_id]["name"], mapped_module_ids[source_id]] for source_id in module_ids],
            ),
            "",
            "## Column Mapping",
            "",
            rows_to_markdown_table(
                ["source_column_id", "column_name", "target_column_id"],
                [[source_id, module_cols_by_id[source_id]["name"], mapped_column_ids[source_id]] for source_id in column_ids],
            ),
            "",
            "## Warnings",
            "",
        ]
        report_lines.extend([f"- {warning}" for warning in warnings] or ["- None"])
        report_lines.extend(["", "## Notes", ""])
        report_lines.extend([f"- {note}" for note in notes] or ["- None"])

        write_sql_file(output_dir / "target_insert.sql", target_header, target_statements)
        (output_dir / "mapping_report.md").write_text("\n".join(report_lines) + "\n", encoding="utf-8")

        print(f"Wrote: {output_dir / 'source_data.sql'}")
        print(f"Wrote: {output_dir / 'target_insert.sql'}")
        print(f"Wrote: {output_dir / 'mapping_report.md'}")
        if warnings:
            print("Warnings:")
            for warning in warnings:
                print(f"- {warning}")
        return 0
    finally:
        source_conn.close()
        if target_conn is not None:
            target_conn.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except MigrationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
