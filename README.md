# SQL Server `.bak` to MySQL Dump

Restore a Microsoft SQL Server backup file in a temporary Docker container, read the database with Python, and export a MySQL-compatible `.sql` dump with snake_case table and column names.

The script is designed to work with different SQL Server `.bak` files. It does not assume a fixed database name, backup set position, logical file name, or MySQL database name.

## Features

- Restores a SQL Server `.bak` file using Docker and SQL Server 2022.
- Automatically selects the latest full database backup set in the `.bak`.
- Supports `.bak` files with multiple backup sets using `--backup-position`.
- Reads logical data/log file names from the backup metadata automatically.
- Exports all user tables from all user schemas by default.
- Converts table and column names to snake_case.
- Writes MySQL `CREATE TABLE` and batched `INSERT` statements.
- Maps common SQL Server data types to MySQL-friendly types.
- Can export from an already running SQL Server database without restoring a `.bak`.

## Requirements

- Docker
- Python 3.10 or newer
- Python package:

```bash
pip install pymssql
```

The restore path uses this Docker image:

```text
mcr.microsoft.com/mssql/server:2022-latest
```

## Quick Start

Place your `.bak` file in the project folder, then run:

```bash
python export_sqlserver_to_mysql.py ssms.bak
```

By default, the script:

- starts a temporary SQL Server Docker container
- restores the latest full database backup set
- creates a MySQL dump named after the source database, for example `mysql_db.sql`
- removes the temporary Docker container when finished

## Common Commands

Export a backup with a custom output file:

```bash
python export_sqlserver_to_mysql.py ssms.bak -o output.sql
```

Use a custom MySQL database name inside the dump:

```bash
python export_sqlserver_to_mysql.py ssms.bak --mysql-database my_database -o my_database.sql
```

Restore a specific backup set from a `.bak` file:

```bash
python export_sqlserver_to_mysql.py db_backup.bak --backup-position 3
```

Export only one schema:

```bash
python export_sqlserver_to_mysql.py ssms.bak --schema dbo
```

Export multiple schemas:

```bash
python export_sqlserver_to_mysql.py ssms.bak --schema dbo --schema sales
```

Keep the temporary SQL Server container running after export:

```bash
python export_sqlserver_to_mysql.py ssms.bak --keep-container
```

Export from an existing SQL Server database instead of a `.bak`:

```bash
python export_sqlserver_to_mysql.py --database MyDatabase --server 127.0.0.1 --port 14333 --user sa --password "YourPassword"
```

## Import Into MySQL

After generating the dump:

```bash
mysql -u root -p < mysql_db.sql
```

Or, if you already created the database and want to control the target manually:

```bash
mysql -u root -p target_database < output.sql
```

## How Backup Selection Works

The script inspects the backup file with:

- `RESTORE HEADERONLY`
- `RESTORE FILELISTONLY`

If you do not pass `--backup-position`, it chooses the latest full database backup in the file.

If the `.bak` has multiple backup sets and you want a specific one, pass:

```bash
python export_sqlserver_to_mysql.py db_backup.bak --backup-position 3
```

This avoids hard-coded assumptions like `FILE = 3`, fixed logical names, or a fixed database name.

## Naming Behavior

The script converts exported MySQL identifiers to snake_case:

- `AccountBondDetails` becomes `account_bond_details`
- `AspNetUserRoles` becomes `asp_net_user_roles`

If two tables would become the same snake_case name, the script adds schema context and numeric suffixes as needed.

The default MySQL database name is the snake_case version of the source SQL Server database name. You can override it with:

```bash
--mysql-database CustomName
```

## Supported Export Scope

The script exports:

- user tables
- columns
- primary keys
- identity columns as `AUTO_INCREMENT`
- table data

It does not currently export:

- views
- stored procedures
- functions
- triggers
- foreign key constraints
- indexes other than primary keys and required identity indexes

## Useful Options

```text
backup                         Path to a SQL Server .bak file
-o, --output                   Output MySQL dump path
--mysql-database               MySQL database name written in the dump
--restore-database             SQL Server database name used inside the temporary container
--backup-position              Backup set FILE position to restore
--schema                       Export only a specific SQL Server schema. Can be repeated
--database                     Existing SQL Server database to export when no .bak file is supplied
--server                       SQL Server host for existing-database exports
--port                         SQL Server port or temporary Docker host port
--user                         SQL Server username for existing-database exports
--password                     SQL Server password and temporary Docker SA password
--keep-container               Leave the temporary Docker container running
```

Run the built-in help any time:

```bash
python export_sqlserver_to_mysql.py --help
```

## Troubleshooting

### Cannot find file ID on device

This usually means the wrong backup set position was selected. The current script chooses the latest full backup automatically. If you still need a specific set, use:

```bash
--backup-position 1
```

### Docker port is already in use

The default host port is `14333`. Use another port:

```bash
python export_sqlserver_to_mysql.py ssms.bak --port 14334
```

### SQL Server container remains after a failed run

Remove it manually:

```bash
docker rm -f sql-to-mysql-restore
```

### Backup is not compatible with SQL Server 2022

SQL Server can restore backups from older supported SQL Server versions, but not from newer versions. If the backup was created by a newer SQL Server than the Docker image supports, use a matching or newer SQL Server image.

## Repository Hygiene

Database backups and generated SQL dumps can be large and sensitive. In most cases, avoid committing files like:

```text
*.bak
*.sql
```

Keep only the script, README, and small supporting files in GitHub unless you intentionally want to publish sample data.
