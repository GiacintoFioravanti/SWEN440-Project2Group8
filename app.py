import io
import json
import os
import random
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import requests
from flask import Flask, jsonify, render_template, request
from werkzeug.utils import secure_filename

import poll_templates
from poll_templates import DEFAULT_POLL, DEFAULT_POLL_ID, TemplateError


SERVICE_ROOT = "https://seappserver1.se.rit.edu"
ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}
MAX_POLL_NAME_LENGTH = 80
MAX_POLL_DESCRIPTION_LENGTH = 500
REVIEW_PROBLEM_PREFIXES = ("Missing required fields:", "Invalid values:")


class ServiceError(Exception):
    """Raised when an upstream forms service returns an unusable response."""


class PollNotFound(LookupError):
    """Raised when a request names a poll that does not exist."""


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def database_connection(database_path):
    connection = sqlite3.connect(database_path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def add_column_if_missing(connection, table, column, definition):
    columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def initialize_database(database_path):
    with database_connection(database_path) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS polls (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                description TEXT NOT NULL DEFAULT '',
                template_json TEXT NOT NULL,
                is_default INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                storage_path TEXT NOT NULL,
                source TEXT NOT NULL,
                source_ref TEXT UNIQUE,
                status TEXT NOT NULL,
                data_json TEXT NOT NULL DEFAULT '{}',
                missing_fields_json TEXT NOT NULL DEFAULT '[]',
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS poll_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL UNIQUE REFERENCES jobs(id),
                data_json TEXT NOT NULL,
                missing_fields_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS review_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL UNIQUE REFERENCES jobs(id),
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            );
            """
        )
        # migrate databases created before poll templates existed
        add_column_if_missing(connection, "jobs", "poll_id", "TEXT REFERENCES polls(id)")
        add_column_if_missing(connection, "jobs", "invalid_fields_json", "TEXT NOT NULL DEFAULT '[]'")
        add_column_if_missing(connection, "jobs", "unmapped_json", "TEXT NOT NULL DEFAULT '{}'")
        add_column_if_missing(connection, "poll_results", "poll_id", "TEXT REFERENCES polls(id)")
        add_column_if_missing(connection, "poll_results", "template_json", "TEXT")
        add_column_if_missing(connection, "poll_results", "invalid_fields_json", "TEXT NOT NULL DEFAULT '[]'")
        add_column_if_missing(connection, "poll_results", "unmapped_json", "TEXT NOT NULL DEFAULT '{}'")

        now = utc_now()
        default_template_json = json.dumps(DEFAULT_POLL["template"])
        connection.execute(
            """
            INSERT OR IGNORE INTO polls
            (id, name, description, template_json, is_default, created_at, updated_at)
            VALUES (?, ?, ?, ?, 1, ?, ?)
            """,
            (
                DEFAULT_POLL_ID,
                DEFAULT_POLL["name"],
                DEFAULT_POLL["description"],
                default_template_json,
                now,
                now,
            ),
        )
        connection.execute(
            "UPDATE jobs SET poll_id = ? WHERE poll_id IS NULL", (DEFAULT_POLL_ID,)
        )
        connection.execute(
            """
            UPDATE poll_results
            SET poll_id = COALESCE(poll_id, ?), template_json = COALESCE(template_json, ?)
            WHERE poll_id IS NULL OR template_json IS NULL
            """,
            (DEFAULT_POLL_ID, default_template_json),
        )
        connection.execute(
            """
            UPDATE jobs
            SET status = 'retry', error = 'The server restarted before processing finished. Retry this job.',
                updated_at = ?
            WHERE status IN ('queued', 'processing')
            """,
            (now,),
        )


def row_to_poll(row):
    poll = dict(row)
    poll["template"] = json.loads(poll.pop("template_json"))
    poll["is_default"] = bool(poll["is_default"])
    return poll


def get_poll(connection, poll_id):
    row = connection.execute("SELECT * FROM polls WHERE id = ?", (poll_id,)).fetchone()
    return row_to_poll(row) if row is not None else None


def resolve_poll(connection, poll_id):
    if poll_id:
        poll = get_poll(connection, poll_id)
        if poll is None:
            raise PollNotFound("The selected poll was not found. Refresh and choose another poll.")
        return poll
    row = connection.execute(
        "SELECT * FROM polls WHERE is_default = 1 ORDER BY created_at LIMIT 1"
    ).fetchone()
    return row_to_poll(row)


def parse_poll_payload(payload):
    if not isinstance(payload, dict):
        raise TemplateError("Send the poll as a JSON object.")
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise TemplateError("Give the poll a name.")
    name = " ".join(name.split())
    if len(name) > MAX_POLL_NAME_LENGTH:
        raise TemplateError(f"Poll names can be at most {MAX_POLL_NAME_LENGTH} characters.")
    description = payload.get("description") or ""
    if not isinstance(description, str) or len(description) > MAX_POLL_DESCRIPTION_LENGTH:
        raise TemplateError(
            f"Poll descriptions must be text of at most {MAX_POLL_DESCRIPTION_LENGTH} characters."
        )
    template = poll_templates.validate_template(payload.get("template"))
    return name, description.strip(), template


def parser_pairs(parsed):
    if not isinstance(parsed, dict) or not isinstance(parsed.get("allFields"), list):
        raise ServiceError("Parser response did not contain an allFields list.")
    return [
        (item.get("fieldName"), item.get("fieldValue"))
        for item in parsed["allFields"]
        if isinstance(item, dict) and item.get("fieldName") is not None
    ]


def normalize_parser_output(parsed, template=None):
    fields, _unmapped, _invalid = poll_templates.map_to_template(
        parser_pairs(parsed), template or DEFAULT_POLL["template"]
    )
    return fields


def missing_required_fields(fields, template=None):
    return poll_templates.missing_required_fields(fields, template or DEFAULT_POLL["template"])


def extract_text(file_path, filename, config):
    with open(file_path, "rb") as image_file:
        response = requests.post(
            config["OCR_SUBMIT_URL"],
            files={"file": (filename, image_file)},
            timeout=config["SERVICE_TIMEOUT"],
        )
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict):
        raise ServiceError("OCR submission returned an unexpected response.")
    output_path = result.get("_outputFilePath")
    if not output_path:
        raise ServiceError("OCR service did not return an output file path.")

    for attempt in range(config["OCR_POLL_ATTEMPTS"]):
        response = requests.get(
            config["OCR_RESULT_URL"],
            params={"filename": output_path},
            timeout=config["SERVICE_TIMEOUT"],
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ServiceError("OCR polling returned an unexpected response.")
        if result.get("_fileReady"):
            text = result.get("_fileData")
            if not isinstance(text, str) or not text.strip():
                raise ServiceError("OCR service returned an empty text result.")
            return text
        if attempt + 1 < config["OCR_POLL_ATTEMPTS"]:
            time.sleep(config["OCR_POLL_INTERVAL"])
    raise ServiceError("OCR service did not finish before the polling limit.")


def parse_text(text, config):
    response = requests.post(
        config["PARSER_URL"],
        files={"file": ("ocr.txt", io.BytesIO(text.encode("utf-8")), "text/plain")},
        timeout=config["SERVICE_TIMEOUT"],
    )
    response.raise_for_status()
    return parser_pairs(response.json())


def process_job(app, job_id):
    database_path = app.config["DATABASE"]
    with database_connection(database_path) as connection:
        job = connection.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if job is None:
            return
        connection.execute(
            "UPDATE jobs SET status = 'processing', error = NULL, updated_at = ? WHERE id = ?",
            (utc_now(), job_id),
        )
        file_path = job["storage_path"]
        filename = job["filename"]
        poll = resolve_poll(connection, job["poll_id"])
        template = poll["template"]

    try:
        text = extract_text(file_path, filename, app.config)
        pairs = parse_text(text, app.config)
    except (
        OSError,
        ValueError,
        ServiceError,
        requests.exceptions.RequestException,
    ) as error:
        with database_connection(database_path) as connection:
            connection.execute(
                "UPDATE jobs SET status = 'retry', error = ?, updated_at = ? WHERE id = ?",
                (str(error) or error.__class__.__name__, utc_now(), job_id),
            )
        return

    fields, unmapped, invalid = poll_templates.map_to_template(pairs, template)
    missing = poll_templates.missing_required_fields(fields, template)
    review_reason = poll_templates.review_reason(missing, invalid)
    if review_reason is None and random.random() < app.config["REVIEW_SAMPLE_RATE"]:
        review_reason = "Selected for routine quality review."

    now = utc_now()
    status = "needs_review" if review_reason else "complete"
    data_json = json.dumps(fields)
    missing_json = json.dumps(missing)
    invalid_json = json.dumps(invalid)
    unmapped_json = json.dumps(unmapped)
    with database_connection(database_path) as connection:
        connection.execute(
            """
            INSERT INTO poll_results
            (job_id, poll_id, template_json, data_json, missing_fields_json,
             invalid_fields_json, unmapped_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                poll["id"],
                json.dumps(template),
                data_json,
                missing_json,
                invalid_json,
                unmapped_json,
                now,
            ),
        )
        if review_reason:
            connection.execute(
                """
                INSERT INTO review_queue (job_id, reason, created_at)
                VALUES (?, ?, ?)
                """,
                (job_id, review_reason, now),
            )
        connection.execute(
            """
            UPDATE jobs
            SET status = ?, poll_id = ?, data_json = ?, missing_fields_json = ?,
                invalid_fields_json = ?, unmapped_json = ?, error = NULL, updated_at = ?
            WHERE id = ?
            """,
            (status, poll["id"], data_json, missing_json, invalid_json, unmapped_json, now, job_id),
        )


JOB_SELECT = """
    SELECT j.*, p.name AS poll_name,
           COALESCE(r.template_json, p.template_json) AS template_json
    FROM jobs j
    LEFT JOIN polls p ON p.id = j.poll_id
    LEFT JOIN poll_results r ON r.job_id = j.id
"""


def decode_json_columns(row):
    result = dict(row)
    result["data"] = json.loads(result.pop("data_json"))
    result["missing_fields"] = json.loads(result.pop("missing_fields_json"))
    result["invalid_fields"] = json.loads(result.pop("invalid_fields_json", None) or "[]")
    result["unmapped"] = json.loads(result.pop("unmapped_json", None) or "{}")
    template_json = result.pop("template_json", None)
    result["template"] = json.loads(template_json) if template_json else None
    return result


def row_to_job(row):
    return decode_json_columns(row)


def row_to_result(row):
    return decode_json_columns(row)


def fetch_job(connection, job_id):
    row = connection.execute(JOB_SELECT + " WHERE j.id = ?", (job_id,)).fetchone()
    return row_to_job(row) if row is not None else None


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        DATABASE=os.path.join(app.instance_path, "poll-workflow.sqlite3"),
        UPLOAD_FOLDER=os.path.join(app.instance_path, "uploads"),
        MAX_CONTENT_LENGTH=12 * 1024 * 1024,
        SERVICE_TIMEOUT=(10, 60),
        OCR_SUBMIT_URL=f"{SERVICE_ROOT}/ocrservice/api/processfileasync",
        OCR_RESULT_URL=f"{SERVICE_ROOT}/OCRService/api/GetProcessedFile",
        DM_LIST_URL=f"{SERVICE_ROOT}/dmservice/api/listfiles",
        DM_DOWNLOAD_URL=f"{SERVICE_ROOT}/dmservice/api/downloadfile",
        PARSER_URL=f"{SERVICE_ROOT}/parserservice/api/ReadForm",
        OCR_POLL_ATTEMPTS=15,
        OCR_POLL_INTERVAL=5,
        REVIEW_SAMPLE_RATE=0.1,
        BACKGROUND_PROCESSING=True,
    )
    if test_config:
        app.config.update(test_config)
    os.makedirs(app.instance_path, exist_ok=True)
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    initialize_database(app.config["DATABASE"])
    executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="form-job")
    app.extensions["job_executor"] = executor

    def enqueue(job_id):
        if app.config["BACKGROUND_PROCESSING"]:
            executor.submit(app.config["PROCESS_JOB"], app, job_id)

    app.config.setdefault("PROCESS_JOB", process_job)

    def store_file(file_bytes, filename, source, poll_id, source_ref=None):
        safe_name = secure_filename(filename)
        extension = Path(safe_name).suffix.lower()
        if not safe_name or extension not in ALLOWED_EXTENSIONS:
            raise ValueError("Upload an image file (PNG, JPG, TIFF, or BMP).")

        job_id = str(uuid.uuid4())
        stored_path = os.path.join(app.config["UPLOAD_FOLDER"], f"{job_id}{extension}")
        with open(stored_path, "wb") as saved_file:
            saved_file.write(file_bytes)
        now = utc_now()
        try:
            with database_connection(app.config["DATABASE"]) as connection:
                connection.execute(
                    """
                    INSERT INTO jobs
                    (id, filename, storage_path, source, source_ref, poll_id, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                    """,
                    (job_id, safe_name, stored_path, source, source_ref, poll_id, now, now),
                )
        except sqlite3.IntegrityError:
            os.remove(stored_path)
            with database_connection(app.config["DATABASE"]) as connection:
                existing = connection.execute(
                    "SELECT id FROM jobs WHERE source_ref = ?", (source_ref,)
                ).fetchone()
                return fetch_job(connection, existing["id"]), False
        enqueue(job_id)
        with database_connection(app.config["DATABASE"]) as connection:
            return fetch_job(connection, job_id), True

    def requested_poll(poll_id):
        if poll_id is not None and not isinstance(poll_id, str):
            raise PollNotFound("Choose a poll from the list.")
        with database_connection(app.config["DATABASE"]) as connection:
            return resolve_poll(connection, poll_id)

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.errorhandler(413)
    def request_entity_too_large(_error):
        return jsonify({"error": "The upload is too large. Each request is limited to 12 MB."}), 413


    @app.get("/api/polls")
    def list_polls():
        with database_connection(app.config["DATABASE"]) as connection:
            rows = connection.execute(
                """
                SELECT p.*, COUNT(j.id) AS form_count
                FROM polls p LEFT JOIN jobs j ON j.poll_id = p.id
                GROUP BY p.id
                ORDER BY p.is_default DESC, p.created_at
                """
            ).fetchall()
        return jsonify([row_to_poll(row) for row in rows])

    @app.get("/api/polls/<poll_id>")
    def read_poll(poll_id):
        with database_connection(app.config["DATABASE"]) as connection:
            poll = get_poll(connection, poll_id)
        if poll is None:
            return jsonify({"error": "Poll was not found."}), 404
        return jsonify(poll)

    @app.post("/api/polls")
    def create_poll():
        try:
            name, description, template = parse_poll_payload(request.get_json(silent=True))
        except TemplateError as error:
            return jsonify({"error": str(error)}), 400
        poll_id = str(uuid.uuid4())
        now = utc_now()
        try:
            with database_connection(app.config["DATABASE"]) as connection:
                connection.execute(
                    """
                    INSERT INTO polls (id, name, description, template_json, is_default, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 0, ?, ?)
                    """,
                    (poll_id, name, description, json.dumps(template), now, now),
                )
                poll = get_poll(connection, poll_id)
        except sqlite3.IntegrityError:
            return jsonify({"error": f"A poll named “{name}” already exists."}), 409
        return jsonify(poll), 201

    @app.put("/api/polls/<poll_id>")
    def update_poll(poll_id):
        try:
            name, description, template = parse_poll_payload(request.get_json(silent=True))
        except TemplateError as error:
            return jsonify({"error": str(error)}), 400
        try:
            with database_connection(app.config["DATABASE"]) as connection:
                cursor = connection.execute(
                    """
                    UPDATE polls SET name = ?, description = ?, template_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (name, description, json.dumps(template), utc_now(), poll_id),
                )
                if cursor.rowcount == 0:
                    return jsonify({"error": "Poll was not found."}), 404
                poll = get_poll(connection, poll_id)
        except sqlite3.IntegrityError:
            return jsonify({"error": f"A poll named “{name}” already exists."}), 409
        return jsonify(poll)


    @app.get("/api/jobs")
    def list_jobs():
        with database_connection(app.config["DATABASE"]) as connection:
            rows = connection.execute(
                JOB_SELECT + " ORDER BY j.created_at DESC LIMIT 100"
            ).fetchall()
        return jsonify([row_to_job(row) for row in rows])

    @app.post("/api/uploads")
    def upload_forms():
        uploads = request.files.getlist("files")
        if not uploads or all(not uploaded.filename for uploaded in uploads):
            return jsonify({"error": "Choose at least one scanned form to upload."}), 400
        try:
            poll = requested_poll(request.form.get("poll_id") or None)
        except PollNotFound as error:
            return jsonify({"error": str(error)}), 400
        jobs = []
        errors = []
        for uploaded in uploads:
            if not uploaded.filename:
                continue
            try:
                job, _ = store_file(
                    uploaded.read(), uploaded.filename, source="upload", poll_id=poll["id"]
                )
                jobs.append(job)
            except ValueError as error:
                errors.append({"filename": uploaded.filename, "error": str(error)})
        if not jobs:
            return jsonify({"error": errors[0]["error"], "rejected": errors}), 400
        return jsonify({"jobs": jobs, "rejected": errors}), 202

    @app.get("/api/repository/files")
    def repository_files():
        try:
            response = requests.get(
                app.config["DM_LIST_URL"],
                headers={"Accept": "application/json"},
                timeout=app.config["SERVICE_TIMEOUT"],
            )
            response.raise_for_status()
            payload = response.json()
        except (ValueError, requests.exceptions.RequestException) as error:
            return jsonify({"error": f"Document repository unavailable: {error}"}), 502

        if not isinstance(payload, list):
            return jsonify({"error": "Document repository returned an unexpected file list."}), 502
        filenames = [
            item.get("fileName")
            for item in payload
            if isinstance(item, dict) and isinstance(item.get("fileName"), str)
        ]
        return jsonify({"files": filenames})

    @app.post("/api/repository/import")
    def import_repository_files():
        payload = request.get_json(silent=True) or {}
        filenames = payload.get("filenames")
        if (
            not isinstance(filenames, list)
            or not filenames
            or any(not isinstance(name, str) for name in filenames)
        ):
            return jsonify({"error": "Select one or more files from the repository."}), 400
        try:
            poll = requested_poll(payload.get("poll_id") or None)
        except PollNotFound as error:
            return jsonify({"error": str(error)}), 400

        jobs = []
        errors = []
        for filename in filenames:
            safe_name = secure_filename(filename)
            if not safe_name or Path(safe_name).suffix.lower() not in ALLOWED_EXTENSIONS:
                errors.append({"filename": filename, "error": "Unsupported image file."})
                continue
            source_ref = f"dm:{safe_name}"
            with database_connection(app.config["DATABASE"]) as connection:
                existing = connection.execute(
                    "SELECT id FROM jobs WHERE source_ref = ?", (source_ref,)
                ).fetchone()
                if existing is not None:
                    jobs.append(fetch_job(connection, existing["id"]))
                    continue
            try:
                response = requests.get(
                    app.config["DM_DOWNLOAD_URL"],
                    params={"filename": safe_name},
                    timeout=app.config["SERVICE_TIMEOUT"],
                )
                response.raise_for_status()
                job, _ = store_file(
                    response.content,
                    safe_name,
                    source="document_repository",
                    poll_id=poll["id"],
                    source_ref=source_ref,
                )
                jobs.append(job)
            except requests.exceptions.RequestException as error:
                errors.append(
                    {"filename": safe_name, "error": f"Document download failed: {error}"}
                )
        if not jobs:
            return jsonify({"error": "No repository files could be queued.", "rejected": errors}), 502
        return jsonify({"jobs": jobs, "rejected": errors}), 202


    @app.get("/api/results")
    def list_results():
        with database_connection(app.config["DATABASE"]) as connection:
            rows = connection.execute(
                """
                SELECT r.id, r.job_id, r.poll_id, r.template_json, r.data_json,
                       r.missing_fields_json, r.invalid_fields_json, r.unmapped_json,
                       r.created_at, j.filename, j.status, p.name AS poll_name
                FROM poll_results r
                JOIN jobs j ON j.id = r.job_id
                LEFT JOIN polls p ON p.id = r.poll_id
                ORDER BY r.created_at DESC LIMIT 100
                """
            ).fetchall()
        return jsonify([row_to_result(row) for row in rows])

    @app.put("/api/results/<job_id>")
    def update_result(job_id):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            return jsonify({"error": "Provide updated form fields as a JSON object."}), 400

        updates = payload["data"]
        if any(not isinstance(value, str) or len(value) > 2000 for value in updates.values()):
            return jsonify({"error": "Form field values must be text no longer than 2000 characters."}), 400

        with database_connection(app.config["DATABASE"]) as connection:
            row = connection.execute(
                """
                SELECT r.data_json, r.template_json
                FROM poll_results r JOIN jobs j ON j.id = r.job_id
                WHERE r.job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if row is None:
                return jsonify({"error": "Processed form was not found."}), 404

            # validate against the snapshot the form was processed with, not the live poll
            template = json.loads(row["template_json"])
            allowed_fields = set(poll_templates.field_keys(template))
            if not updates or any(key not in allowed_fields for key in updates):
                return jsonify({"error": "Provide one or more recognized form fields."}), 400

            fields = json.loads(row["data_json"])
            fields.update(poll_templates.normalize_fields(updates, template))
            missing = poll_templates.missing_required_fields(fields, template)
            invalid = poll_templates.invalid_fields(fields, template)
            problem_reason = poll_templates.review_reason(missing, invalid)
            data_json = json.dumps(fields)
            missing_json = json.dumps(missing)
            invalid_json = json.dumps(invalid)
            review = connection.execute(
                "SELECT status, reason FROM review_queue WHERE job_id = ?", (job_id,)
            ).fetchone()

            if problem_reason:
                if review is None:
                    connection.execute(
                        "INSERT INTO review_queue (job_id, reason, created_at) VALUES (?, ?, ?)",
                        (job_id, problem_reason, utc_now()),
                    )
                else:
                    connection.execute(
                        "UPDATE review_queue SET reason = ?, status = 'pending' WHERE job_id = ?",
                        (problem_reason, job_id),
                    )
                review_status = "pending"
            elif review is not None and review["status"] == "pending":
                if review["reason"].startswith(REVIEW_PROBLEM_PREFIXES):
                    connection.execute(
                        "UPDATE review_queue SET reason = ? WHERE job_id = ?",
                        ("Manual edits saved; review to confirm.", job_id),
                    )
                review_status = "pending"
            else:
                review_status = "reviewed"

            status = "needs_review" if review_status == "pending" else "complete"
            now = utc_now()
            connection.execute(
                """
                UPDATE poll_results
                SET data_json = ?, missing_fields_json = ?, invalid_fields_json = ?
                WHERE job_id = ?
                """,
                (data_json, missing_json, invalid_json, job_id),
            )
            connection.execute(
                """
                UPDATE jobs
                SET data_json = ?, missing_fields_json = ?, invalid_fields_json = ?,
                    status = ?, updated_at = ?
                WHERE id = ?
                """,
                (data_json, missing_json, invalid_json, status, now, job_id),
            )
        return jsonify(
            {
                "job_id": job_id,
                "data": fields,
                "missing_fields": missing,
                "invalid_fields": invalid,
                "status": status,
            }
        )

    @app.get("/api/reviews")
    def list_reviews():
        with database_connection(app.config["DATABASE"]) as connection:
            rows = connection.execute(
                """
                SELECT q.id, q.job_id, q.reason, q.status, q.created_at,
                       j.filename, j.data_json, j.missing_fields_json,
                       j.invalid_fields_json, j.unmapped_json, p.name AS poll_name
                FROM review_queue q
                JOIN jobs j ON j.id = q.job_id
                LEFT JOIN polls p ON p.id = j.poll_id
                ORDER BY q.created_at DESC
                """
            ).fetchall()
        return jsonify([decode_json_columns(row) for row in rows])

    @app.post("/api/reviews/<job_id>/complete")
    def complete_review(job_id):
        with database_connection(app.config["DATABASE"]) as connection:
            cursor = connection.execute(
                "UPDATE review_queue SET status = 'reviewed' WHERE job_id = ? AND status = 'pending'",
                (job_id,),
            )
            if cursor.rowcount == 0:
                return jsonify({"error": "Pending review was not found."}), 404
            connection.execute(
                """
                UPDATE jobs
                SET status = CASE
                    WHEN missing_fields_json = '[]' AND invalid_fields_json = '[]' THEN 'complete'
                    ELSE 'needs_review'
                END,
                updated_at = ?
                WHERE id = ?
                """,
                (utc_now(), job_id),
            )
        return jsonify({"job_id": job_id, "status": "reviewed"})

    @app.post("/api/jobs/<job_id>/retry")
    def retry_job(job_id):
        with database_connection(app.config["DATABASE"]) as connection:
            cursor = connection.execute(
                """
                UPDATE jobs SET status = 'queued', error = NULL, updated_at = ?
                WHERE id = ? AND status = 'retry'
                """,
                (utc_now(), job_id),
            )
            if cursor.rowcount == 0:
                return jsonify({"error": "Retryable job was not found."}), 404
        enqueue(job_id)
        return jsonify({"job_id": job_id, "status": "queued"}), 202

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), debug=False)
