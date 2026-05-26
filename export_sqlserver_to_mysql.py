from __future__ import annotations

import argparse
import datetime as dt
import decimal
import re
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pymssql


CONTAINER_NAME = "sql-to-mysql-restore"
SQLSERVER_IMAGE = "mcr.microsoft.com/mssql/server:2022-latest"
DEFAULT_SA_PASSWORD = "Codex_Strong_Pass_2026!"
DEFAULT_SQLSERVER_PORT = 14333
DEFAULT_OUTPUT_SUFFIX = "_mysql_db.sql"
BATCH_SIZE = 500
MYSQL_IDENTIFIER_LIMIT = 64
MSSQL_IDENTIFIER_LIMIT = 128


@dataclass(frozen=True)
class SqlServerSettings:
    server: str
    port: int
    user: str
    password: str


@dataclass(frozen=True)
class BackupSet:
    position: int
    database_name: str
    backup_finish_date: dt.datetime | None
    backup_type: int
    backup_type_description: str


@dataclass(frozen=True)
class RestoreResult:
    restore_database: str
    source_database: str
    backup_set: BackupSet


def snake_case(name: str) -> str:
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    name = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", name)
    name = re.sub(r"[^0-9A-Za-z]+", "_", name)
    name = re.sub(r"_+", "_", name).strip("_").lower()
    return name


def safe_name(value: Any, fallback: str) -> str:
    return snake_case(str(value or "")) or fallback


def limit_identifier(identifier: str, limit: int) -> str:
    return identifier[:limit].rstrip("_") or "x"


def unique_identifiers(
    items: list[tuple[Any, str]],
    fallback_prefix: str,
    limit: int = MYSQL_IDENTIFIER_LIMIT,
) -> dict[Any, str]:
    names: dict[Any, str] = {}
    used: set[str] = set()

    for index, (key, raw_name) in enumerate(items, start=1):
        base = safe_name(raw_name, f"{fallback_prefix}_{index}")
        base = limit_identifier(base, limit)
        name = base
        suffix = 2

        while name in used:
            suffix_text = f"_{suffix}"
            head_limit = max(1, limit - len(suffix_text))
            head = limit_identifier(base, head_limit)
            name = f"{head}{suffix_text}"
            suffix += 1

        names[key] = name
        used.add(name)

    return names


def default_restore_database_name(source_database: str) -> str:
    base = safe_name(source_database, "restored_database")
    return limit_identifier(f"{base}_restore", MSSQL_IDENTIFIER_LIMIT)


def default_mysql_database_name(source_database: str) -> str:
    return limit_identifier(safe_name(source_database, "exported_database"), MYSQL_IDENTIFIER_LIMIT)


def default_output_path(mysql_database: str) -> Path:
    return Path(f"{mysql_database}{DEFAULT_OUTPUT_SUFFIX}")


def q(identifier: str) -> str:
    return "`" + identifier.replace("`", "``") + "`"


def bracket(identifier: str) -> str:
    return "[" + identifier.replace("]", "]]") + "]"


def sql_string(value: str) -> str:
    return "N'" + value.replace("'", "''") + "'"


def clean_text(value: Any) -> str:
    return str(value or "").strip()


def run(command: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=check, capture_output=True, text=True)


def run_stream(command: list[str]) -> None:
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert process.stdout is not None
    for line in process.stdout:
        print(line.rstrip(), flush=True)
    return_code = process.wait()
    if return_code:
        raise subprocess.CalledProcessError(return_code, command)


def remove_container() -> None:
    run(["docker", "rm", "-f", CONTAINER_NAME], check=False)


def start_sqlserver_container(backup: Path, port: int, password: str) -> None:
    backup_dir = backup.resolve().parent
    remove_container()
    print("Starting temporary SQL Server container...", flush=True)
    run(
        [
            "docker",
            "run",
            "-e",
            "ACCEPT_EULA=Y",
            "-e",
            f"MSSQL_SA_PASSWORD={password}",
            "-p",
            f"{port}:1433",
            "--name",
            CONTAINER_NAME,
            "-v",
            f"{backup_dir}:/backup",
            "-d",
            SQLSERVER_IMAGE,
        ]
    )


def connect(
    settings: SqlServerSettings,
    database: str = "master",
    retries: int = 60,
    timeout: int = 30,
) -> pymssql.Connection:
    last_error: Exception | None = None
    for _ in range(retries):
        try:
            return pymssql.connect(
                server=settings.server,
                port=settings.port,
                user=settings.user,
                password=settings.password,
                database=database,
                charset="UTF-8",
                login_timeout=3,
                timeout=timeout,
            )
        except Exception as exc:
            last_error = exc
            time.sleep(2)
    raise RuntimeError("SQL Server did not become ready in time") from last_error


def sqlcmd_query(password: str, query: str) -> list[str]:
    return [
        "docker",
        "exec",
        CONTAINER_NAME,
        "/opt/mssql-tools18/bin/sqlcmd",
        "-S",
        "localhost",
        "-U",
        "sa",
        "-P",
        password,
        "-C",
        "-b",
        "-t",
        "0",
        "-Q",
        query,
    ]


def wait_for_sqlcmd(password: str, retries: int = 90) -> None:
    print("Waiting for SQL Server to accept connections...", flush=True)
    command = sqlcmd_query(password, "SELECT 1")
    last_output = ""
    for _ in range(retries):
        result = run(command, check=False)
        last_output = (result.stdout or "") + (result.stderr or "")
        if result.returncode == 0:
            print("SQL Server is ready.", flush=True)
            return
        time.sleep(2)
    raise RuntimeError("SQL Server did not become ready in time:\n" + last_output)


def fetch_restore_header(settings: SqlServerSettings, backup_path: str) -> list[dict[str, Any]]:
    conn = connect(settings, "master", retries=1)
    try:
        cur = conn.cursor(as_dict=True)
        cur.execute(f"RESTORE HEADERONLY FROM DISK = {sql_string(backup_path)}")
        return list(cur.fetchall())
    finally:
        conn.close()


def fetch_restore_filelist(
    settings: SqlServerSettings,
    backup_path: str,
    position: int,
) -> list[dict[str, Any]]:
    conn = connect(settings, "master", retries=1)
    try:
        cur = conn.cursor(as_dict=True)
        cur.execute(
            f"RESTORE FILELISTONLY FROM DISK = {sql_string(backup_path)} WITH FILE = {position}"
        )
        return list(cur.fetchall())
    finally:
        conn.close()


def int_value(value: Any) -> int:
    return int(value or 0)


def backup_finish_sort_value(row: dict[str, Any]) -> dt.datetime:
    value = row.get("BackupFinishDate")
    if isinstance(value, dt.datetime):
        return value
    return dt.datetime.min


def format_backup_sets(header_rows: list[dict[str, Any]]) -> str:
    lines = []
    for row in header_rows:
        position = int_value(row.get("Position"))
        database_name = clean_text(row.get("DatabaseName")) or "<unknown>"
        backup_type = clean_text(row.get("BackupTypeDescription")) or str(row.get("BackupType"))
        finished = row.get("BackupFinishDate")
        lines.append(f"  FILE={position}: {database_name}, {backup_type}, finished {finished}")
    return "\n".join(lines)


def choose_backup_set(
    header_rows: list[dict[str, Any]],
    requested_position: int | None,
) -> BackupSet:
    if not header_rows:
        raise RuntimeError("The backup file does not contain any readable backup sets.")

    if requested_position is not None:
        matches = [row for row in header_rows if int_value(row.get("Position")) == requested_position]
        if not matches:
            available = format_backup_sets(header_rows)
            raise RuntimeError(
                f"Backup set FILE={requested_position} was not found. Available backup sets:\n{available}"
            )
        selected = matches[0]
    else:
        full_database_backups = [
            row
            for row in header_rows
            if int_value(row.get("BackupType")) == 1
            or clean_text(row.get("BackupTypeDescription")).lower() == "database"
        ]
        if not full_database_backups:
            available = format_backup_sets(header_rows)
            raise RuntimeError(
                "No full database backup set was found. Available backup sets:\n" + available
            )
        selected = sorted(
            full_database_backups,
            key=lambda row: (backup_finish_sort_value(row), int_value(row.get("Position"))),
        )[-1]

    backup_type = int_value(selected.get("BackupType"))
    backup_type_description = clean_text(selected.get("BackupTypeDescription"))
    if backup_type != 1 and backup_type_description.lower() != "database":
        raise RuntimeError(
            "The selected backup set is not a full database backup. "
            "Use a .bak file that contains a full database backup."
        )

    database_name = clean_text(selected.get("DatabaseName")) or "restored_database"
    return BackupSet(
        position=int_value(selected.get("Position")),
        database_name=database_name,
        backup_finish_date=selected.get("BackupFinishDate"),
        backup_type=backup_type,
        backup_type_description=backup_type_description or "Database",
    )


def build_move_clauses(filelist_rows: list[dict[str, Any]], restore_database: str) -> list[str]:
    if not filelist_rows:
        raise RuntimeError("SQL Server did not return any files for the selected backup set.")

    base = safe_name(restore_database, "restored_database")
    counters = {"D": 0, "L": 0}
    clauses: list[str] = []
    used_targets: set[str] = set()

    for row in filelist_rows:
        logical_name = clean_text(row.get("LogicalName"))
        file_type = clean_text(row.get("Type")).upper()

        if not logical_name:
            raise RuntimeError("The backup contains a file without a logical name.")
        if file_type not in {"D", "L"}:
            raise RuntimeError(
                f"Unsupported SQL Server backup file type {file_type!r} for logical file "
                f"{logical_name!r}. Only data and log files are handled automatically."
            )

        counters[file_type] += 1
        if file_type == "L":
            label = "log"
            suffix = ".ldf"
            ordinal = counters[file_type]
        else:
            label = "data"
            suffix = ".mdf" if counters[file_type] == 1 else ".ndf"
            ordinal = counters[file_type]

        target = f"/var/opt/mssql/data/{base}_{label}_{ordinal}{suffix}"
        dedupe = 2
        while target in used_targets:
            target = f"/var/opt/mssql/data/{base}_{label}_{ordinal}_{dedupe}{suffix}"
            dedupe += 1
        used_targets.add(target)
        clauses.append(f"MOVE {sql_string(logical_name)} TO {sql_string(target)}")

    return clauses


def restore_backup(
    backup: Path,
    settings: SqlServerSettings,
    requested_position: int | None,
    restore_database_override: str | None,
) -> RestoreResult:
    backup_path = "/backup/" + backup.name
    wait_for_sqlcmd(settings.password)

    header_rows = fetch_restore_header(settings, backup_path)
    backup_set = choose_backup_set(header_rows, requested_position)
    restore_database = restore_database_override or default_restore_database_name(backup_set.database_name)
    restore_database = limit_identifier(restore_database, MSSQL_IDENTIFIER_LIMIT)
    filelist_rows = fetch_restore_filelist(settings, backup_path, backup_set.position)
    move_clauses = build_move_clauses(filelist_rows, restore_database)

    finished = backup_set.backup_finish_date.isoformat(sep=" ") if backup_set.backup_finish_date else "unknown"
    print(
        f"Selected backup set FILE={backup_set.position}: "
        f"{backup_set.database_name} ({backup_set.backup_type_description}, finished {finished}).",
        flush=True,
    )

    print("Verifying selected backup set...", flush=True)
    run_stream(
        sqlcmd_query(
            settings.password,
            f"RESTORE VERIFYONLY FROM DISK = {sql_string(backup_path)} WITH FILE = {backup_set.position}",
        )
    )

    print(f"Restoring backup into SQL Server database {restore_database!r}...", flush=True)
    move_sql = ",\n            ".join(move_clauses)
    restore_sql = f"""
        IF DB_ID({sql_string(restore_database)}) IS NOT NULL
        BEGIN
            ALTER DATABASE {bracket(restore_database)} SET SINGLE_USER WITH ROLLBACK IMMEDIATE;
            DROP DATABASE {bracket(restore_database)};
        END;
        RESTORE DATABASE {bracket(restore_database)}
        FROM DISK = {sql_string(backup_path)}
        WITH FILE = {backup_set.position},
            {move_sql},
            REPLACE,
            RECOVERY,
            STATS = 10;
        """
    run_stream(sqlcmd_query(settings.password, restore_sql))
    print("Restore complete.", flush=True)
    return RestoreResult(
        restore_database=restore_database,
        source_database=backup_set.database_name,
        backup_set=backup_set,
    )


def mysql_type(column: dict[str, Any], indexed: bool) -> str:
    type_name = clean_text(column["type_name"]).lower()
    max_length = int_value(column["max_length"])
    precision = int_value(column["precision"])
    scale = min(int_value(column["scale"]), 6)
    identity = bool(column["is_identity"])

    integer_identity = " AUTO_INCREMENT" if identity else ""
    if type_name == "int":
        return "INT" + integer_identity
    if type_name == "bigint":
        return "BIGINT" + integer_identity
    if type_name == "smallint":
        return "SMALLINT" + integer_identity
    if type_name == "tinyint":
        return "TINYINT" + integer_identity
    if type_name == "bit":
        return "TINYINT(1)"
    if type_name == "float":
        return "DOUBLE"
    if type_name == "real":
        return "FLOAT"
    if type_name in {"decimal", "numeric"}:
        precision = precision or 18
        return f"DECIMAL({precision},{int_value(column['scale'])})"
    if type_name in {"money", "smallmoney"}:
        return "DECIMAL(19,4)"
    if type_name in {"datetime", "smalldatetime"}:
        return "DATETIME"
    if type_name == "datetime2":
        return f"DATETIME({scale})"
    if type_name == "datetimeoffset":
        return "VARCHAR(34)"
    if type_name == "date":
        return "DATE"
    if type_name == "time":
        return f"TIME({scale})"
    if type_name == "uniqueidentifier":
        return "CHAR(36)"
    if type_name in {"nvarchar", "nchar"}:
        if max_length == -1:
            return "LONGTEXT"
        length = max(1, max_length // 2)
        if indexed and length > 191:
            length = 191
        if type_name == "nchar" and length <= 255:
            return f"CHAR({length})"
        return f"VARCHAR({length})"
    if type_name in {"varchar", "char"}:
        if max_length == -1:
            return "LONGTEXT"
        length = max(1, max_length)
        if indexed and length > 191:
            length = 191
        if type_name == "char" and length <= 255:
            return f"CHAR({length})"
        return f"VARCHAR({length})"
    if type_name in {"text", "ntext", "xml", "sql_variant"}:
        return "LONGTEXT"
    if type_name in {"varbinary", "binary"}:
        if max_length == -1:
            return "LONGBLOB"
        length = max(1, max_length)
        if type_name == "binary" and length <= 255:
            return f"BINARY({length})"
        return f"VARBINARY({length})"
    if type_name in {"image", "geography", "geometry", "hierarchyid"}:
        return "LONGBLOB"
    if type_name in {"timestamp", "rowversion"}:
        return "BINARY(8)"
    return "LONGTEXT"


def sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return "NULL" if value != value else repr(value)
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "0x" + bytes(value).hex()
    if isinstance(value, dt.datetime):
        return "'" + value.strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".") + "'"
    if isinstance(value, dt.date):
        return "'" + value.isoformat() + "'"
    if isinstance(value, dt.time):
        return "'" + value.strftime("%H:%M:%S.%f").rstrip("0").rstrip(".") + "'"

    text = str(value)
    text = (
        text.replace("\\", "\\\\")
        .replace("\0", "\\0")
        .replace("'", "''")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
        .replace("\x1a", "\\Z")
    )
    return "'" + text + "'"


def fetch_columns(
    conn: pymssql.Connection,
    schemas: set[str] | None,
) -> list[dict[str, Any]]:
    cur = conn.cursor(as_dict=True)
    cur.execute(
        """
        SELECT
            s.name AS schema_name,
            t.name AS table_name,
            t.object_id,
            c.name AS column_name,
            ty.name AS type_name,
            c.max_length,
            c.precision,
            c.scale,
            c.is_nullable,
            c.is_identity,
            c.column_id
        FROM sys.tables t
        JOIN sys.schemas s ON t.schema_id = s.schema_id
        JOIN sys.columns c ON t.object_id = c.object_id
        JOIN sys.types ty ON c.system_type_id = ty.system_type_id
            AND ty.user_type_id = ty.system_type_id
        WHERE t.is_ms_shipped = 0
          AND s.name NOT IN ('sys', 'INFORMATION_SCHEMA')
        ORDER BY s.name, t.name, c.column_id
        """
    )
    rows = list(cur.fetchall())
    if schemas is None:
        return rows
    return [row for row in rows if row["schema_name"] in schemas]


def fetch_primary_keys(
    conn: pymssql.Connection,
    schemas: set[str] | None,
) -> dict[int, list[str]]:
    cur = conn.cursor(as_dict=True)
    cur.execute(
        """
        SELECT
            t.object_id,
            s.name AS schema_name,
            c.name AS column_name,
            ic.key_ordinal
        FROM sys.key_constraints kc
        JOIN sys.tables t ON kc.parent_object_id = t.object_id
        JOIN sys.schemas s ON t.schema_id = s.schema_id
        JOIN sys.index_columns ic ON kc.parent_object_id = ic.object_id AND kc.unique_index_id = ic.index_id
        JOIN sys.columns c ON ic.object_id = c.object_id AND ic.column_id = c.column_id
        WHERE kc.type = 'PK'
          AND t.is_ms_shipped = 0
          AND s.name NOT IN ('sys', 'INFORMATION_SCHEMA')
        ORDER BY s.name, t.name, ic.key_ordinal
        """
    )
    keys: dict[int, list[str]] = {}
    for row in cur.fetchall():
        if schemas is not None and row["schema_name"] not in schemas:
            continue
        keys.setdefault(row["object_id"], []).append(row["column_name"])
    return keys


def build_table_names(tables: dict[int, dict[str, Any]]) -> dict[int, str]:
    base_names = {
        object_id: safe_name(table["table_name"], f"table_{index}")
        for index, (object_id, table) in enumerate(tables.items(), start=1)
    }
    counts = Counter(base_names.values())
    items: list[tuple[int, str]] = []

    for object_id, table in tables.items():
        raw_name = table["table_name"]
        if counts[base_names[object_id]] > 1:
            raw_name = f"{table['schema_name']}_{table['table_name']}"
        items.append((object_id, raw_name))

    return unique_identifiers(items, "table")


def export_dump(
    settings: SqlServerSettings,
    sqlserver_database: str,
    mysql_database: str,
    output: Path,
    schemas: set[str] | None = None,
) -> None:
    print(f"Connecting to SQL Server database {sqlserver_database!r}...", flush=True)
    conn = connect(settings, sqlserver_database, retries=1, timeout=120)
    columns = fetch_columns(conn, schemas)
    primary_keys = fetch_primary_keys(conn, schemas)
    cur = conn.cursor()

    tables: dict[int, dict[str, Any]] = {}
    for column in columns:
        object_id = column["object_id"]
        table = tables.setdefault(
            object_id,
            {
                "schema_name": column["schema_name"],
                "table_name": column["table_name"],
                "columns": [],
            },
        )
        table["columns"].append(column)

    table_names = build_table_names(tables)

    print(f"Exporting {len(tables)} tables to {output}...", flush=True)
    with output.open("w", encoding="utf-8", newline="\n") as out:
        out.write("SET NAMES utf8mb4;\n")
        out.write("SET FOREIGN_KEY_CHECKS=0;\n")
        out.write(f"DROP DATABASE IF EXISTS {q(mysql_database)};\n")
        out.write(f"CREATE DATABASE {q(mysql_database)} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\n")
        out.write(f"USE {q(mysql_database)};\n\n")

        total_rows = 0
        sorted_tables = sorted(
            tables.items(),
            key=lambda item: (item[1]["schema_name"], item[1]["table_name"]),
        )
        for index, (object_id, table) in enumerate(sorted_tables, start=1):
            schema_name = table["schema_name"]
            table_name = table["table_name"]
            target_table = table_names[object_id]
            table_columns = table["columns"]
            column_names = unique_identifiers(
                [(column["column_id"], column["column_name"]) for column in table_columns],
                "column",
            )
            column_names_by_source = {
                column["column_name"]: column_names[column["column_id"]]
                for column in table_columns
            }

            pk = primary_keys.get(object_id, [])
            parts: list[str] = []
            for column in table_columns:
                source_column = column["column_name"]
                target_column = column_names[column["column_id"]]
                definition = f"{q(target_column)} {mysql_type(column, source_column in pk)}"
                definition += " NULL" if column["is_nullable"] else " NOT NULL"
                parts.append(definition)

            if pk:
                parts.append(
                    "PRIMARY KEY ("
                    + ", ".join(q(column_names_by_source[column]) for column in pk)
                    + ")"
                )

            used_index_names: set[str] = set()
            for column in table_columns:
                if column["is_identity"] and column["column_name"] not in pk:
                    target_column = column_names[column["column_id"]]
                    index_name = limit_identifier(
                        f"ix_{target_table}_{target_column}_auto",
                        MYSQL_IDENTIFIER_LIMIT,
                    )
                    suffix = 2
                    while index_name in used_index_names:
                        suffix_text = f"_{suffix}"
                        index_name = (
                            limit_identifier(
                                f"ix_{target_table}_{target_column}_auto",
                                MYSQL_IDENTIFIER_LIMIT - len(suffix_text),
                            )
                            + suffix_text
                        )
                        suffix += 1
                    used_index_names.add(index_name)
                    parts.append(f"KEY {q(index_name)} ({q(target_column)})")

            out.write(f"DROP TABLE IF EXISTS {q(target_table)};\n")
            out.write(f"CREATE TABLE {q(target_table)} (\n  " + ",\n  ".join(parts) + "\n")
            out.write(") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci ROW_FORMAT=DYNAMIC;\n\n")

            source_columns = [column["column_name"] for column in table_columns]
            target_columns = [column_names[column["column_id"]] for column in table_columns]
            source = f"{bracket(schema_name)}.{bracket(table_name)}"
            print(
                f"[{index}/{len(sorted_tables)}] Exporting {source} -> {target_table}",
                flush=True,
            )
            cur.execute(f"SELECT {', '.join(bracket(column) for column in source_columns)} FROM {source}")

            while True:
                rows = cur.fetchmany(BATCH_SIZE)
                if not rows:
                    break
                values = ["(" + ", ".join(sql_literal(value) for value in row) + ")" for row in rows]
                out.write(
                    f"INSERT INTO {q(target_table)} ("
                    + ", ".join(q(column) for column in target_columns)
                    + ") VALUES\n"
                    + ",\n".join(values)
                    + ";\n\n"
                )
                total_rows += len(rows)
                if total_rows and total_rows % 10000 == 0:
                    print(f"  {total_rows} rows written...", flush=True)

        out.write("SET FOREIGN_KEY_CHECKS=1;\n")

    conn.close()
    print(f"Wrote {output} with {len(tables)} tables and {total_rows} rows.", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Restore a SQL Server .bak with Docker and export a MySQL dump with snake_case identifiers."
    )
    parser.add_argument(
        "backup",
        nargs="?",
        type=Path,
        help="Path to a SQL Server .bak file. If omitted, use --database to export an existing SQL Server database.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="Output MySQL dump path. Default: <mysql_database>_mysql_db.sql",
    )
    parser.add_argument(
        "--mysql-database",
        help="MySQL database name to write in the dump. Default: snake_case of the source SQL Server database.",
    )
    parser.add_argument(
        "--restore-database",
        help="SQL Server database name to restore into. Default: <source_database>_restore.",
    )
    parser.add_argument(
        "--backup-position",
        type=int,
        help="Backup set FILE position to restore. Default: latest full database backup in the .bak file.",
    )
    parser.add_argument(
        "--schema",
        action="append",
        dest="schemas",
        help="Only export this SQL Server schema. Can be supplied multiple times. Default: all user schemas.",
    )
    parser.add_argument(
        "--database",
        help="Existing SQL Server database to export when no .bak path is supplied.",
    )
    parser.add_argument(
        "--server",
        default="127.0.0.1",
        help="SQL Server host for existing-database exports. Default: 127.0.0.1",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_SQLSERVER_PORT,
        help=f"Host port for SQL Server. Default: {DEFAULT_SQLSERVER_PORT}",
    )
    parser.add_argument(
        "--user",
        default="sa",
        help="SQL Server username for existing-database exports. Default: sa",
    )
    parser.add_argument(
        "--password",
        default=DEFAULT_SA_PASSWORD,
        help="SQL Server password. Also used as the temporary Docker SA password.",
    )
    parser.add_argument(
        "--keep-container",
        action="store_true",
        help="Leave the temporary SQL Server Docker container running after export.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    started_container = False
    schemas = set(args.schemas) if args.schemas else None

    if args.backup:
        backup = args.backup.resolve()
        if not backup.exists():
            raise FileNotFoundError(backup)

        settings = SqlServerSettings(
            server="127.0.0.1",
            port=args.port,
            user="sa",
            password=args.password,
        )
        start_sqlserver_container(backup, args.port, args.password)
        started_container = True
        restore_result = restore_backup(
            backup,
            settings,
            args.backup_position,
            args.restore_database,
        )
        sqlserver_database = restore_result.restore_database
        source_database = restore_result.source_database
    else:
        if not args.database:
            raise SystemExit("Supply a .bak file, or pass --database to export an existing SQL Server database.")
        settings = SqlServerSettings(
            server=args.server,
            port=args.port,
            user=args.user,
            password=args.password,
        )
        sqlserver_database = args.database
        source_database = args.database

    mysql_database = (
        limit_identifier(args.mysql_database.strip() or "exported_database", MYSQL_IDENTIFIER_LIMIT)
        if args.mysql_database
        else default_mysql_database_name(source_database)
    )
    output = args.output or default_output_path(mysql_database)

    try:
        export_dump(settings, sqlserver_database, mysql_database, output, schemas)
    finally:
        if started_container and not args.keep_container:
            print("Cleaning up temporary SQL Server container...")
            remove_container()


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        if exc.stdout:
            print(exc.stdout)
        if exc.stderr:
            print(exc.stderr, file=sys.stderr)
        raise
