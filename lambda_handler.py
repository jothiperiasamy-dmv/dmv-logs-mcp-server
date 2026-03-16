"""
AWS Lambda MCP Server — S3 CSV Logs Query Tools

Tools:
  1. list_log_files           — List all CSV log files in the S3 bucket
  2. read_log_file            — Read contents of a specific CSV log file
  3. search_logs              — Search across all logs by any field value
  4. get_log_stats            — Get statistics (file count, date range, unique users)
  5. query_logs_by_date       — Filter logs by date range
  6. query_logs_by_user       — Filter logs by username or email
  7. get_response_time_stats  — Analyze response time performance metrics
  8. query_logs               — Execute SQL query against all log data
"""

import csv
import io
import json
import logging
import os
import re
import sqlite3

import boto3
from awslabs.mcp_lambda_handler import MCPLambdaHandler

# ----------------------------------------------------------------------------
# LOGGING
# ----------------------------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="[%(levelname)s]: %(message)s")
logger = logging.getLogger(__name__)

# ----------------------------------------------------------------------------
# MCP HANDLER
# ----------------------------------------------------------------------------
mcp = MCPLambdaHandler(
    name="S3 CSV Logs Query MCP Server",
    version="1.1.0",
)

# ----------------------------------------------------------------------------
# CONFIG
# ----------------------------------------------------------------------------
BUCKET = os.getenv("S3_BUCKET", "logs-analysis-mcp")
PREFIX = os.getenv("S3_PREFIX", "data/")
REGION = os.getenv("APP_REGION", "us-west-2")
MAX_RESULTS = 200

# Module-level S3 client — reused across warm Lambda invocations
_s3_client = boto3.client("s3", region_name=REGION)

DATE_PATTERN = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")


# ----------------------------------------------------------------------------
# HELPERS
# ----------------------------------------------------------------------------
def _list_csvs():
    paginator = _s3_client.get_paginator("list_objects_v2")
    files = []
    for page in paginator.paginate(Bucket=BUCKET, Prefix=PREFIX):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.endswith(".csv"):
                files.append({
                    "key": key,
                    "filename": key.split("/")[-1],
                    "size_bytes": obj["Size"],
                    "last_modified": obj["LastModified"].isoformat(),
                })
    return files


def _read_csv(key):
    resp = _s3_client.get_object(Bucket=BUCKET, Key=key)
    content = resp["Body"].read().decode("utf-8")
    reader = csv.DictReader(io.StringIO(content))
    return list(reader)


def _read_all_with_files():
    """Read all CSV files, returning (files_metadata, all_records).

    Avoids the previous bug where _list_csvs was called twice —
    once explicitly and once inside _read_all.
    """
    files = _list_csvs()
    records = []
    for f in files:
        rows = _read_csv(f["key"])
        for r in rows:
            r["_source_file"] = f["filename"]
        records.extend(rows)
    return files, records


def _extract_date(filename):
    """Extract YYYY-MM-DD from cloudwatch filename pattern using regex."""
    match = DATE_PATTERN.search(filename)
    if match:
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return None


def _validate_date(date_str):
    """Validate YYYY-MM-DD format."""
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str))


def _safe_float(value):
    """Convert a string to float, stripping common suffixes like 's' (seconds)."""
    if not value:
        return None
    try:
        cleaned = value.strip().rstrip("sS")
        return float(cleaned)
    except (ValueError, TypeError, AttributeError):
        return None


def _error(msg):
    return json.dumps({"error": msg})


# ----------------------------------------------------------------------------
# MCP TOOLS
# ----------------------------------------------------------------------------
@mcp.tool()
def list_log_files() -> str:
    """List all CSV log files in the S3 bucket with size and date info.

    Returns a JSON object with:
    - bucket: The S3 bucket name (logs-analysis-mcp)
    - total_files: Number of CSV files found
    - files: Array of file objects, each containing:
        - key: Full S3 key path (e.g. data/cloudwatch-to-s3-stream-2-2026-02-28-...)
        - filename: Just the filename
        - size_bytes: File size in bytes
        - last_modified: ISO timestamp of last modification

    Example prompt: "List all CSV log files in my S3 logs bucket"
    """
    try:
        files = _list_csvs()
        return json.dumps({
            "bucket": BUCKET,
            "total_files": len(files),
            "files": files,
        }, indent=2)
    except Exception as e:
        logger.exception("list_log_files failed")
        return _error(str(e))


@mcp.tool()
def read_log_file(filename: str) -> str:
    """Read the full contents of a specific CSV log file from S3.

    Returns a JSON object with:
    - filename: The requested file name
    - total_records: Number of data rows in the CSV
    - columns: List of column headers (RequestId, StartTime, UserPrompt, UserName,
      Email, SessionId, EndTime, Knowledgebase_Input_Timestamp, Knowledgebase_Input,
      Knowledgebase_Response_Timestamp, Knowledgebase_Response, Knowledge_Retrieval_Time,
      Final_Response, AnswerSource, ResponseTime, LLM_Generated_Query_Time)
    - records: Array of row objects with column name/value pairs

    Example prompt: "Read the contents of cloudwatch-to-s3-stream-2-2026-02-28-06-55-20-...csv"

    Args:
        filename: The CSV filename. Use list_log_files to get available filenames.
    """
    try:
        # Prevent path traversal
        if "/" in filename or "\\" in filename or ".." in filename:
            return _error("Invalid filename — must not contain path separators or '..'")

        key = f"{PREFIX}{filename}"
        records = _read_csv(key)
        columns = list(records[0].keys()) if records else []
        return json.dumps({
            "filename": filename,
            "total_records": len(records),
            "columns": columns,
            "records": records,
        }, indent=2)
    except _s3_client.exceptions.NoSuchKey:
        return _error(f"File not found: {filename}. Use list_log_files to see available files.")
    except Exception as e:
        logger.exception("read_log_file failed")
        return _error(str(e))


@mcp.tool()
def search_logs(field: str, value: str) -> str:
    """Search across all CSV log files for records where a specific field matches a value.
    Performs case-insensitive partial matching. Scans all files in the bucket.

    Returns a JSON object with:
    - search_field: The column that was searched
    - search_value: The value searched for
    - total_scanned: Total records scanned across all files
    - matches_found: Number of matching records
    - results_truncated: Whether results were capped at the limit
    - records: Array of matching row objects (max 200 results)

    Valid fields: RequestId, StartTime, UserPrompt, UserName, Email, SessionId,
    EndTime, Knowledgebase_Input_Timestamp, Knowledgebase_Input,
    Knowledgebase_Response_Timestamp, Knowledgebase_Response,
    Knowledge_Retrieval_Time, Final_Response, AnswerSource, ResponseTime,
    LLM_Generated_Query_Time

    Example prompts:
    - "Search all logs where AnswerSource contains Knowledgebase"
    - "Find all log entries with UserPrompt containing DMV appointment"

    Args:
        field: Column name to search (e.g. 'UserName', 'Email', 'AnswerSource', 'UserPrompt')
        value: Value to search for (case-insensitive partial match)
    """
    try:
        _, all_records = _read_all_with_files()

        if all_records:
            valid_fields = [k for k in all_records[0].keys() if not k.startswith("_")]
            if field not in valid_fields:
                return json.dumps({"error": f"Invalid field: {field}", "valid_fields": valid_fields})

        value_lower = value.lower()
        matches = [r for r in all_records if value_lower in r.get(field, "").lower()]
        return json.dumps({
            "search_field": field,
            "search_value": value,
            "total_scanned": len(all_records),
            "matches_found": len(matches),
            "results_truncated": len(matches) > MAX_RESULTS,
            "records": matches[:MAX_RESULTS],
        }, indent=2)
    except Exception as e:
        logger.exception("search_logs failed")
        return _error(str(e))


@mcp.tool()
def get_log_stats() -> str:
    """Get overall statistics about all CSV log files in the S3 bucket.

    Returns a JSON object with:
    - bucket: S3 bucket name
    - total_files: Number of CSV files
    - total_records: Total data rows across all files
    - date_range: Earliest and latest dates extracted from filenames
    - unique_users: Count of distinct UserName values
    - unique_emails: Count of distinct Email values
    - unique_sessions: Count of distinct SessionId values
    - answer_source_breakdown: Count of records per AnswerSource value
    - total_size_bytes: Combined file size
    - columns: List of CSV column headers

    Example prompt: "Show me the stats for my log files"
    """
    try:
        files, all_records = _read_all_with_files()

        dates = [d for f in files if (d := _extract_date(f["filename"]))]
        users = {r["UserName"] for r in all_records if r.get("UserName")}
        emails = {r["Email"] for r in all_records if r.get("Email")}
        sessions = {r["SessionId"] for r in all_records if r.get("SessionId")}

        # Answer source breakdown
        answer_sources = {}
        for r in all_records:
            src = r.get("AnswerSource", "Unknown")
            answer_sources[src] = answer_sources.get(src, 0) + 1

        columns = list(all_records[0].keys()) if all_records else []

        return json.dumps({
            "bucket": BUCKET,
            "total_files": len(files),
            "total_records": len(all_records),
            "date_range": {
                "earliest": min(dates) if dates else None,
                "latest": max(dates) if dates else None,
            },
            "unique_users": len(users),
            "unique_emails": len(emails),
            "unique_sessions": len(sessions),
            "answer_source_breakdown": answer_sources,
            "total_size_bytes": sum(f["size_bytes"] for f in files),
            "columns": columns,
        }, indent=2)
    except Exception as e:
        logger.exception("get_log_stats failed")
        return _error(str(e))


@mcp.tool()
def query_logs_by_date(start_date: str, end_date: str = "") -> str:
    """Get log records filtered by date range. Dates are extracted from the
    CloudWatch log filenames (e.g. cloudwatch-to-s3-stream-2-2026-02-28-... yields 2026-02-28).

    Returns a JSON object with:
    - date_range: The start and end dates used for filtering
    - files_matched: Number of CSV files within the date range
    - total_records: Total data rows from matched files
    - results_truncated: Whether results were capped at the limit
    - records: Array of row objects (max 200 results), each with _source_file field

    Example prompts:
    - "Get all log records from 2026-02-28"
    - "Show logs between 2026-02-01 and 2026-02-28"

    Args:
        start_date: Start date in YYYY-MM-DD format (e.g. '2026-02-28')
        end_date: End date in YYYY-MM-DD format. If omitted, defaults to start_date (single day query)
    """
    try:
        if not _validate_date(start_date):
            return _error(f"Invalid start_date format: '{start_date}'. Use YYYY-MM-DD.")
        if end_date and not _validate_date(end_date):
            return _error(f"Invalid end_date format: '{end_date}'. Use YYYY-MM-DD.")

        if not end_date:
            end_date = start_date

        files = _list_csvs()
        matched = [f for f in files if (d := _extract_date(f["filename"])) and start_date <= d <= end_date]

        records = []
        for f in matched:
            rows = _read_csv(f["key"])
            for r in rows:
                r["_source_file"] = f["filename"]
            records.extend(rows)

        return json.dumps({
            "date_range": {"start": start_date, "end": end_date},
            "files_matched": len(matched),
            "total_records": len(records),
            "results_truncated": len(records) > MAX_RESULTS,
            "records": records[:MAX_RESULTS],
        }, indent=2)
    except Exception as e:
        logger.exception("query_logs_by_date failed")
        return _error(str(e))


@mcp.tool()
def query_logs_by_user(user: str) -> str:
    """Get all log records for a specific user. Searches both UserName and Email
    fields across all CSV files using case-insensitive partial matching.

    Returns a JSON object with:
    - search_user: The username/email searched for
    - total_scanned: Total records scanned across all files
    - matches_found: Number of matching records
    - results_truncated: Whether results were capped at the limit
    - records: Array of matching row objects (max 200 results)

    Example prompts:
    - "Find all log entries for user john.doe"
    - "Show me all requests from email@example.com"

    Args:
        user: Username or email to search for (case-insensitive partial match)
    """
    try:
        _, all_records = _read_all_with_files()
        user_lower = user.lower()
        matches = [
            r for r in all_records
            if user_lower in r.get("UserName", "").lower()
            or user_lower in r.get("Email", "").lower()
        ]
        return json.dumps({
            "search_user": user,
            "total_scanned": len(all_records),
            "matches_found": len(matches),
            "results_truncated": len(matches) > MAX_RESULTS,
            "records": matches[:MAX_RESULTS],
        }, indent=2)
    except Exception as e:
        logger.exception("query_logs_by_user failed")
        return _error(str(e))


@mcp.tool()
def get_response_time_stats() -> str:
    """Analyze response time performance across all log entries.

    Returns a JSON object with:
    - total_records: Number of records with valid ResponseTime
    - avg_response_time: Average ResponseTime in seconds
    - min_response_time: Fastest response time
    - max_response_time: Slowest response time
    - p50_response_time: Median response time
    - p90_response_time: 90th percentile response time
    - p99_response_time: 99th percentile response time
    - slow_requests: Top 10 slowest requests with UserPrompt and AnswerSource
    - avg_by_answer_source: Average ResponseTime grouped by AnswerSource

    Example prompts:
    - "What are the response time stats?"
    - "Show me the slowest requests"
    - "What's the average response time by answer source?"
    """
    try:
        _, all_records = _read_all_with_files()

        # Parse response times
        timed_records = []
        for r in all_records:
            t = _safe_float(r.get("ResponseTime"))
            if t is not None:
                timed_records.append((t, r))

        if not timed_records:
            return _error("No records with valid ResponseTime found.")

        times = sorted(t for t, _ in timed_records)
        n = len(times)

        def percentile(pct):
            idx = int(n * pct / 100)
            return round(times[min(idx, n - 1)], 4)

        # Group by AnswerSource
        source_times = {}
        for t, r in timed_records:
            src = r.get("AnswerSource", "Unknown")
            source_times.setdefault(src, []).append(t)

        avg_by_source = {
            src: round(sum(ts) / len(ts), 4)
            for src, ts in source_times.items()
        }

        # Top 10 slowest
        timed_records.sort(key=lambda x: x[0], reverse=True)
        slow = [
            {
                "ResponseTime": t,
                "UserPrompt": r.get("UserPrompt", ""),
                "AnswerSource": r.get("AnswerSource", ""),
                "UserName": r.get("UserName", ""),
                "_source_file": r.get("_source_file", ""),
            }
            for t, r in timed_records[:10]
        ]

        return json.dumps({
            "total_records": n,
            "avg_response_time": round(sum(times) / n, 4),
            "min_response_time": round(times[0], 4),
            "max_response_time": round(times[-1], 4),
            "p50_response_time": percentile(50),
            "p90_response_time": percentile(90),
            "p99_response_time": percentile(99),
            "slow_requests": slow,
            "avg_by_answer_source": avg_by_source,
        }, indent=2)
    except Exception as e:
        logger.exception("get_response_time_stats failed")
        return _error(str(e))


@mcp.tool()
def query_logs(query: str) -> str:
    """Execute a SQL query against the DMV log data stored in S3.

    All CSV files from s3://logs-analysis-mcp/data/ are loaded into an in-memory
    SQLite table called 'logs'. Write a standard SQL SELECT query to analyze the data.

    Table: logs
    Columns (all TEXT, cast to REAL for numeric ops):
      - RequestId           (UUID, unique per request)
      - StartTime           (ISO timestamp)
      - UserPrompt          (the user's question text)
      - UserName            (username, may be empty)
      - Email               (email, may be empty)
      - SessionId           (session UUID, groups related requests)
      - EndTime             (ISO timestamp)
      - Knowledgebase_Input_Timestamp
      - Knowledgebase_Input
      - Knowledgebase_Response_Timestamp
      - Knowledgebase_Response
      - Knowledge_Retrieval_Time  (seconds as text like '5.237s', use CAST(REPLACE(col,'s','') AS REAL))
      - Final_Response      (the bot's response text)
      - AnswerSource        ('BEDROCK_KNOWLEDGE_BASE' or empty string)
      - ResponseTime        (seconds as text like '7.462s', use CAST(REPLACE(col,'s','') AS REAL))
      - LLM_Model_ID        (model identifier)
      - LLM_Generated_Query_Time  (seconds as text, same format)
      - _source_file        (CSV filename the record came from)

    IMPORTANT: Numeric columns (ResponseTime, Knowledge_Retrieval_Time, LLM_Generated_Query_Time)
    are stored as text with an 's' suffix (e.g. '7.462s'). To use them numerically:
      CAST(REPLACE(ResponseTime, 's', '') AS REAL)

    Example SQL queries:
      - SELECT UserPrompt, COUNT(*) as cnt FROM logs WHERE UserPrompt NOT IN ('Bootstrap.Miles.001','English','Welcome','Status') GROUP BY UserPrompt ORDER BY cnt DESC LIMIT 20
      - SELECT SessionId, COUNT(*) as request_count FROM logs GROUP BY SessionId ORDER BY request_count DESC
      - SELECT UserPrompt, ResponseTime, AnswerSource FROM logs WHERE CAST(REPLACE(ResponseTime,'s','') AS REAL) > 5 ORDER BY CAST(REPLACE(ResponseTime,'s','') AS REAL) DESC
      - SELECT AnswerSource, COUNT(*) as cnt, ROUND(AVG(CAST(REPLACE(ResponseTime,'s','') AS REAL)),2) as avg_time FROM logs GROUP BY AnswerSource
      - SELECT UserPrompt, ResponseTime, AnswerSource FROM logs WHERE UserPrompt LIKE '%DUI%'
      - SELECT COUNT(*) FROM logs WHERE AnswerSource = 'BEDROCK_KNOWLEDGE_BASE'
      - SELECT UserPrompt, ResponseTime FROM logs ORDER BY CAST(REPLACE(ResponseTime,'s','') AS REAL) DESC LIMIT 10
      - SELECT SessionId, COUNT(*) as cnt, ROUND(AVG(CAST(REPLACE(Knowledge_Retrieval_Time,'s','') AS REAL)),2) as avg_retrieval FROM logs WHERE Knowledge_Retrieval_Time != '' GROUP BY SessionId ORDER BY avg_retrieval DESC

    Args:
        query: A SQL SELECT query to run against the 'logs' table.
    """
    try:
        # Only allow SELECT queries
        q_stripped = query.strip().rstrip(";")
        if not q_stripped.upper().startswith("SELECT"):
            return _error("Only SELECT queries are allowed.")

        # Block dangerous statements
        q_upper = q_stripped.upper()
        for forbidden in ["DROP", "DELETE", "INSERT", "UPDATE", "ALTER", "CREATE", "ATTACH"]:
            if forbidden in q_upper:
                return _error(f"Forbidden SQL keyword: {forbidden}. Only SELECT queries are allowed.")

        # Load all CSV data
        _, all_records = _read_all_with_files()
        if not all_records:
            return _error("No records found in S3 bucket.")

        # Create in-memory SQLite database
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row

        # Create table with all columns as TEXT
        columns = list(all_records[0].keys())
        col_defs = ", ".join(f'"{c}" TEXT' for c in columns)
        conn.execute(f"CREATE TABLE logs ({col_defs})")

        # Insert all records
        placeholders = ", ".join("?" for _ in columns)
        col_names = ", ".join(f'"{c}"' for c in columns)
        conn.executemany(
            f"INSERT INTO logs ({col_names}) VALUES ({placeholders})",
            [tuple(r.get(c, "") for c in columns) for r in all_records],
        )

        # Execute the query
        cursor = conn.execute(q_stripped)
        result_columns = [desc[0] for desc in cursor.description]
        rows = cursor.fetchall()
        conn.close()

        results = [dict(zip(result_columns, row)) for row in rows]

        return json.dumps({
            "sql": query,
            "total_records_in_table": len(all_records),
            "rows_returned": len(results),
            "columns": result_columns,
            "results": results[:MAX_RESULTS],
        }, indent=2)

    except sqlite3.OperationalError as e:
        return _error(f"SQL error: {e}")
    except Exception as e:
        logger.exception("query_logs failed")
        return _error(str(e))


# ----------------------------------------------------------------------------
# ENTRY POINT
# ----------------------------------------------------------------------------
def lambda_handler(event, context):
    logger.info("Event: %s", json.dumps(event)[:500])
    return mcp.handle_request(event, context)
