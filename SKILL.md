---
name: scdeap-db-util
description: Export SCDEAP BI view configuration from one PostgreSQL database and generate remapped manual INSERT SQL for another database with the same table structure. Use when asked to migrate 创达/SCDEAP database table data across databases, especially t_bi_view, t_bi_view_col, t_bi_module, and t_bi_module_col rows where t_bi_view_col.module_id and column_id must be resolved by t_bi_module.name and t_bi_module_col.name in the target database without executing target INSERT/UPDATE SQL.
---

# SCDEAP DB Util

Use this skill for SCDEAP BI view configuration migration across PostgreSQL databases with the same table structure.

## Guardrails

- Only run `SELECT` queries against the source and target databases unless the user explicitly asks to execute generated SQL.
- Do not execute the generated target SQL for the user. Produce files for manual review and execution.
- Do not store database passwords in the skill. Accept JDBC URLs or PostgreSQL connection strings as runtime inputs only.
- Preserve the source `t_bi_view` row data except generate a new target `t_bi_view.id`, set every generated `t_bi_view_col.view_id` to that new target view ID, and set target `create_date`/`update_date` to the SQL generation time. Remap `t_bi_view_col.module_id` and `t_bi_view_col.column_id` to target database IDs.
- Resolve target `module_id` with `select id from t_bi_module where name = <source module name>` first. If the exact target module name is missing and both tables expose `data_source`, allow a unique `data_source` match and record it in `mapping_report.md`.
- Resolve target `column_id` with `select id from t_bi_module_col where name = <source column name>` first. If the exact target column name is missing, allow a unique case-insensitive name match. If duplicate column names exist and the column table has `module_id`, disambiguate with the mapped target module when possible; otherwise stop and report the ambiguity.

## Script

Use `scripts/export_bi_view.py` for the standard workflow. It requires Python plus `psycopg` or `psycopg2`.

Set `skillDir` to the directory that contains this `SKILL.md`. Typical install locations include `.agents\skills\scdeap-db-util` for Codex/OpenCode project skills, `$HOME\.claude\skills\scdeap-db-util` for Claude Code personal skills, and `.claude\skills\scdeap-db-util` for Claude Code project skills.

PowerShell example:

```powershell
$skillDir = ".agents\skills\scdeap-db-util"
python "$skillDir\scripts\export_bi_view.py" `
  --source-jdbc "jdbc:postgresql://source-host:5432/source_db?currentSchema=public&user=source_user&password=source_password" `
  --target-jdbc "jdbc:postgresql://target-host:5432/target_db?currentSchema=public&user=target_user&password=target_password" `
  --view-no "jy_eqdBasic8000pip_list_table" `
  --output-dir ".\db_migration_output\jy_eqdBasic8000pip_list_table"
```

If the target database credentials are unavailable or failing, export only the source snapshot:

```powershell
$skillDir = ".agents\skills\scdeap-db-util"
python "$skillDir\scripts\export_bi_view.py" `
  --source-jdbc "jdbc:postgresql://source-host:5432/source_db?currentSchema=public&user=source_user&password=source_password" `
  --view-no "jy_eqdBasic8000pip_list_table" `
  --output-dir ".\db_migration_output\jy_eqdBasic8000pip_list_table" `
  --source-only
```

If `psycopg` is missing:

```powershell
python -m pip install "psycopg[binary]"
```

## Workflow

1. Fetch one source `t_bi_view` row by `no`.
2. Fetch source `t_bi_view_col` rows by `view_id = t_bi_view.id`.
3. Fetch related source `t_bi_module` rows using the distinct `module_id` values in `t_bi_view_col`.
4. Fetch related source `t_bi_module_col` rows using the distinct `column_id` values in `t_bi_view_col`.
5. Write `source_data.sql` with the raw source rows for the four related tables before any target lookup.
6. If `--source-only` is used, stop after writing `source_data.sql` and a source-only report.
7. Query the target database for matching module and column IDs by source `name`; use the documented `data_source` and case-insensitive fallbacks only when the exact name lookup fails.
8. Generate a new target `t_bi_view.id`, set generated `t_bi_view`/`t_bi_view_col` `create_date` and `update_date` to the current generation time, then write `target_insert.sql` with `t_bi_view` and remapped `t_bi_view_col` INSERT statements only.
9. Write `mapping_report.md` with row counts, source-to-target ID mappings, warnings, and any duplicate or missing lookup problems.

## Output Files

- `source_data.sql`: raw source snapshot for `t_bi_module`, `t_bi_module_col`, `t_bi_view`, and `t_bi_view_col`.
- `target_insert.sql`: manual target SQL containing only `t_bi_view` and remapped `t_bi_view_col` INSERT statements; target `t_bi_view.id` is newly generated, every `t_bi_view_col.view_id` points to it, and `create_date`/`update_date` use the target generation timestamp.
- `mapping_report.md`: human-readable audit trail for mappings and warnings.

## Review Checklist

Before handing results to the user, confirm:

- `target_insert.sql` was generated only after every referenced module and column mapped to a target ID, and `t_bi_view.id` is a newly generated target ID.
- The report warns if the target already has a `t_bi_view.no` or source `id`.
- The report warns if generated `t_bi_view_col.id` values already exist in the target.
- The final response explicitly states that no generated INSERT SQL was executed.
