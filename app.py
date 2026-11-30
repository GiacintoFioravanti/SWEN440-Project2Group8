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


SERVICE_ROOT = "https://seappserver1.se.rit.edu"
TEMPLATE_FIELDS = {
    "First Name": "first_name",
    "Last Name": "last_name",
    "Application Type": "application_type",
    "Address": "address",
    "City": "city",
    "Date": "date",
    "Email": "email",
    "Phone": "phone",
    "Description": "description",
}
REQUIRED_FIELDS = (
    "first_name",
    "last_name",
    "application_type",
    "address",
    "city",
    "email",
    "phone",
)
ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}


class ServiceError(Exception):
    """Raised when an upstream forms service returns an unusable response."""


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


def initialize_database(database_path):
    with database_connection(database_path) as connection:
        connection.executescript(
            """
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
        connection.execute(
            """
            UPDATE jobs
            SET status = 'retry', error = 'The server restarted before processing finished. Retry this job.',
                updated_at = ?
            WHERE status IN ('queued', 'processing')
            """,
            (utc_now(),),
        )


def normalize_parser_output(parsed):
    if not isinstance(parsed, dict) or not isinstance(parsed.get("allFields"), list):
        raise ServiceError("Parser response did not contain an allFields list.")

    fields = {}
    for item in parsed["allFields"]:
        if not isinstance(item, dict):
            continue
        label = item.get("fieldName")
        key = TEMPLATE_FIELDS.get(str(label).strip()) if label is not None else None
        if key is not None:
            value = item.get("fieldValue")
            fields[key] = str(value).strip() if value is not None else ""
    return fields


def missing_required_fields(fields):
    return [
        key
        for key in REQUIRED_FIELDS
        if not str(fields.get(key, "")).strip()
    ]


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
    return normalize_parser_output(response.json())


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

    try:
        text = extract_text(file_path, filename, app.config)
        fields = parse_text(text, app.config)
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

    missing = missing_required_fields(fields)
    sampled_for_review = random.random() < app.config["REVIEW_SAMPLE_RATE"]
    if missing:
        review_reason = "Missing required fields: " + ", ".join(
            TEMPLATE_FIELDS[label]
            for label, key in TEMPLATE_FIELDS.items()
            if key in missing
        )
    elif sampled_for_review:
        review_reason = "Selected for routine quality review."
    else:
        review_reason = None

    now = utc_now()
    status = "needs_review" if review_reason else "complete"
    data_json = json.dumps(fields)
    missing_json = json.dumps(missing)
    with database_connection(database_path) as connection:
        connection.execute(
            """
            INSERT INTO poll_results (job_id, data_json, missing_fields_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (job_id, data_json, missing_json, now),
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
            SET status = ?, data_json = ?, missing_fields_json = ?, error = NULL, updated_at = ?
            WHERE id = ?
            """,
            (status, data_json, missing_json, now, job_id),
        )


def row_to_job(row):
    result = dict(row)
    result["data"] = json.loads(result.pop("data_json"))
    result["missing_fields"] = json.loads(result.pop("missing_fields_json"))
    return result


def row_to_result(row):
    result = dict(row)
    result["data"] = json.loads(result.pop("data_json"))
    result["missing_fields"] = json.loads(result.pop("missing_fields_json"))
    return result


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

    def store_file(file_bytes, filename, source, source_ref=None):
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
                    (id, filename, storage_path, source, source_ref, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)
                    """,
                    (job_id, safe_name, stored_path, source, source_ref, now, now),
                )
        except sqlite3.IntegrityError:
            os.remove(stored_path)
            with database_connection(app.config["DATABASE"]) as connection:
                existing = connection.execute(
                    "SELECT * FROM jobs WHERE source_ref = ?", (source_ref,)
                ).fetchone()
            return row_to_job(existing), False
        enqueue(job_id)
        with database_connection(app.config["DATABASE"]) as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return row_to_job(row), True

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.errorhandler(413)
    def request_entity_too_large(_error):
        return jsonify({"error": "The upload is too large. Each request is limited to 12 MB."}), 413

    @app.get("/api/jobs")
    def list_jobs():
        with database_connection(app.config["DATABASE"]) as connection:
            rows = connection.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT 100"
            ).fetchall()
        return jsonify([row_to_job(row) for row in rows])

    @app.post("/api/uploads")
    def upload_forms():
        uploads = request.files.getlist("files")
        if not uploads or all(not uploaded.filename for uploaded in uploads):
            return jsonify({"error": "Choose at least one scanned form to upload."}), 400
        jobs = []
        errors = []
        for uploaded in uploads:
            if not uploaded.filename:
                continue
            try:
                job, _ = store_file(
                    uploaded.read(), uploaded.filename, source="upload"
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
                    "SELECT * FROM jobs WHERE source_ref = ?", (source_ref,)
                ).fetchone()
            if existing is not None:
                jobs.append(row_to_job(existing))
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
                SELECT r.id, r.job_id, r.data_json, r.missing_fields_json, r.created_at,
                       j.filename, j.status
                FROM poll_results r JOIN jobs j ON j.id = r.job_id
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
        allowed_fields = set(TEMPLATE_FIELDS.values())
        if not updates or any(key not in allowed_fields for key in updates):
            return jsonify({"error": "Provide one or more recognized form fields."}), 400
        if any(not isinstance(value, str) or len(value) > 2000 for value in updates.values()):
            return jsonify({"error": "Form field values must be text no longer than 2000 characters."}), 400

        with database_connection(app.config["DATABASE"]) as connection:
            row = connection.execute(
                """
                SELECT r.data_json
                FROM poll_results r JOIN jobs j ON j.id = r.job_id
                WHERE r.job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if row is None:
                return jsonify({"error": "Processed form was not found."}), 404

            fields = json.loads(row["data_json"])
            fields.update(
                {key: value.strip() for key, value in updates.items()}
            )
            missing = missing_required_fields(fields)
            missing_json = json.dumps(missing)
            data_json = json.dumps(fields)
            review = connection.execute(
                "SELECT status, reason FROM review_queue WHERE job_id = ?", (job_id,)
            ).fetchone()

            if missing:
                reason = "Missing required fields: " + ", ".join(missing)
                if review is None:
                    connection.execute(
                        "INSERT INTO review_queue (job_id, reason, created_at) VALUES (?, ?, ?)",
                        (job_id, reason, utc_now()),
                    )
                    review_status = "pending"
                else:
                    connection.execute(
                        "UPDATE review_queue SET reason = ?, status = 'pending' WHERE job_id = ?",
                        (reason, job_id),
                    )
                    review_status = "pending"
            elif review is not None and review["status"] == "pending":
                if review["reason"].startswith("Missing required fields:"):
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
                SET data_json = ?, missing_fields_json = ?
                WHERE job_id = ?
                """,
                (data_json, missing_json, job_id),
            )
            connection.execute(
                """
                UPDATE jobs
                SET data_json = ?, missing_fields_json = ?, status = ?, updated_at = ?
                WHERE id = ?
                """,
                (data_json, missing_json, status, now, job_id),
            )
        return jsonify(
            {
                "job_id": job_id,
                "data": fields,
                "missing_fields": missing,
                "status": status,
            }
        )

    @app.get("/api/reviews")
    def list_reviews():
        with database_connection(app.config["DATABASE"]) as connection:
            rows = connection.execute(
                """
                SELECT q.id, q.job_id, q.reason, q.status, q.created_at,
                       j.filename, j.data_json, j.missing_fields_json
                FROM review_queue q JOIN jobs j ON j.id = q.job_id
                ORDER BY q.created_at DESC
                """
            ).fetchall()
        reviews = []
        for row in rows:
            review = dict(row)
            review["data"] = json.loads(review.pop("data_json"))
            review["missing_fields"] = json.loads(review.pop("missing_fields_json"))
            reviews.append(review)
        return jsonify(reviews)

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
                    WHEN missing_fields_json = '[]' THEN 'complete'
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
