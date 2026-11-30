import json
import os
import tempfile
import unittest
from io import BytesIO
from unittest.mock import Mock, patch

import app as workflow


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = os.path.join(self.temp_dir.name, "test.sqlite3")
        self.uploads = os.path.join(self.temp_dir.name, "uploads")
        self.web_app = workflow.create_app(
            {
                "TESTING": True,
                "DATABASE": self.database,
                "UPLOAD_FOLDER": self.uploads,
                "BACKGROUND_PROCESSING": False,
                "REVIEW_SAMPLE_RATE": 0,
                "OCR_POLL_ATTEMPTS": 1,
                "OCR_POLL_INTERVAL": 0,
            }
        )
        self.client = self.web_app.test_client()

    def tearDown(self):
        self.temp_dir.cleanup()

    def create_job(self, filename="form.png"):
        job_id = "test-job"
        stored_path = os.path.join(self.uploads, filename)
        with open(stored_path, "wb") as image_file:
            image_file.write(b"image")
        with workflow.database_connection(self.database) as connection:
            connection.execute(
                """
                INSERT INTO jobs
                (id, filename, storage_path, source, status, created_at, updated_at)
                VALUES (?, ?, ?, 'upload', 'queued', 'now', 'now')
                """,
                (job_id, filename, stored_path),
            )
        return job_id

    @staticmethod
    def parser_payload(**overrides):
        fields = {
            "First Name": " Ada ",
            "Last Name": " Lovelace ",
            "Application Type": " community poll ",
            "Address": " 1 Main Street ",
            "City": " London ",
            "Email": " ada@example.com ",
            "Phone": " 555-0100 ",
        }
        fields.update(overrides)
        return {
            "allFields": [
                {"fieldName": label, "fieldValue": value}
                for label, value in fields.items()
            ]
        }

    @patch("app.requests.get")
    @patch("app.requests.post")
    def run_successful_job(self, parser_payload, post, get):
        job_id = self.create_job()
        submit_response = Mock()
        submit_response.json.return_value = {"_outputFilePath": "job/form.txt"}
        submit_response.raise_for_status.return_value = None
        parser_response = Mock()
        parser_response.json.return_value = parser_payload
        parser_response.raise_for_status.return_value = None
        post.side_effect = [submit_response, parser_response]
        result_response = Mock()
        result_response.json.return_value = {
            "_fileReady": True,
            "_fileData": "OCR text",
        }
        result_response.raise_for_status.return_value = None
        get.return_value = result_response
        workflow.process_job(self.web_app, job_id)
        return job_id

    def test_parser_fields_are_trimmed_and_mapped_to_template(self):
        parsed = workflow.normalize_parser_output(self.parser_payload())
        self.assertEqual(parsed["first_name"], "Ada")
        self.assertEqual(parsed["application_type"], "community poll")
        self.assertEqual(workflow.missing_required_fields(parsed), [])

    def test_missing_required_fields_are_saved_and_queued_for_review(self):
        job_id = self.run_successful_job(self.parser_payload(**{"Email": ""}))
        with workflow.database_connection(self.database) as connection:
            job = connection.execute(
                "SELECT status, missing_fields_json FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            result = connection.execute(
                "SELECT data_json FROM poll_results WHERE job_id = ?", (job_id,)
            ).fetchone()
            review = connection.execute(
                "SELECT reason FROM review_queue WHERE job_id = ?", (job_id,)
            ).fetchone()
        self.assertEqual(job["status"], "needs_review")
        self.assertEqual(json.loads(job["missing_fields_json"]), ["email"])
        self.assertEqual(json.loads(result["data_json"])["first_name"], "Ada")
        self.assertIn("email", review["reason"])

    def test_complete_forms_are_saved_to_poll_results(self):
        job_id = self.run_successful_job(self.parser_payload())
        with workflow.database_connection(self.database) as connection:
            job = connection.execute(
                "SELECT status FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            result = connection.execute(
                "SELECT data_json FROM poll_results WHERE job_id = ?", (job_id,)
            ).fetchone()
            review_count = connection.execute(
                "SELECT COUNT(*) FROM review_queue WHERE job_id = ?", (job_id,)
            ).fetchone()[0]
        self.assertEqual(job["status"], "complete")
        self.assertEqual(json.loads(result["data_json"])["email"], "ada@example.com")
        self.assertEqual(review_count, 0)

    def test_complete_forms_selected_for_quality_review_are_still_saved(self):
        self.web_app.config["REVIEW_SAMPLE_RATE"] = 1
        job_id = self.run_successful_job(self.parser_payload())
        with workflow.database_connection(self.database) as connection:
            job = connection.execute(
                "SELECT status FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            result_count = connection.execute(
                "SELECT COUNT(*) FROM poll_results WHERE job_id = ?", (job_id,)
            ).fetchone()[0]
            review_count = connection.execute(
                "SELECT COUNT(*) FROM review_queue WHERE job_id = ?", (job_id,)
            ).fetchone()[0]
        self.assertEqual(job["status"], "needs_review")
        self.assertEqual(result_count, 1)
        self.assertEqual(review_count, 1)

    def test_processed_form_fields_can_be_edited_and_missing_fields_recomputed(self):
        job_id = self.run_successful_job(self.parser_payload(**{"Email": ""}))

        response = self.client.put(
            f"/api/results/{job_id}",
            json={"data": {"email": "ada@example.com", "first_name": " Ada "}},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["missing_fields"], [])
        self.assertEqual(response.get_json()["status"], "needs_review")
        with workflow.database_connection(self.database) as connection:
            job = connection.execute(
                "SELECT status, data_json, missing_fields_json FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            result = connection.execute(
                "SELECT data_json, missing_fields_json FROM poll_results WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            review = connection.execute(
                "SELECT status, reason FROM review_queue WHERE job_id = ?", (job_id,)
            ).fetchone()
        self.assertEqual(job["status"], "needs_review")
        self.assertEqual(json.loads(job["data_json"])["first_name"], "Ada")
        self.assertEqual(json.loads(job["missing_fields_json"]), [])
        self.assertEqual(json.loads(result["data_json"])["email"], "ada@example.com")
        self.assertEqual(json.loads(result["missing_fields_json"]), [])
        self.assertEqual(review["status"], "pending")
        self.assertIn("review to confirm", review["reason"])

    def test_processed_form_edits_reject_unknown_fields(self):
        job_id = self.run_successful_job(self.parser_payload())

        response = self.client.put(
            f"/api/results/{job_id}",
            json={"data": {"unknown": "value"}},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("recognized", response.get_json()["error"])

    def test_editing_out_a_required_value_reopens_review(self):
        job_id = self.run_successful_job(self.parser_payload())

        response = self.client.put(
            f"/api/results/{job_id}",
            json={"data": {"email": ""}},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["missing_fields"], ["email"])
        self.assertEqual(response.get_json()["status"], "needs_review")
        with workflow.database_connection(self.database) as connection:
            review = connection.execute(
                "SELECT status, reason FROM review_queue WHERE job_id = ?", (job_id,)
            ).fetchone()
        self.assertEqual(review["status"], "pending")
        self.assertIn("email", review["reason"])

    def test_marking_a_fixed_result_reviewed_completes_the_job(self):
        job_id = self.run_successful_job(self.parser_payload(**{"Email": ""}))
        self.client.put(
            f"/api/results/{job_id}",
            json={"data": {"email": "ada@example.com"}},
        )

        response = self.client.post(f"/api/reviews/{job_id}/complete")

        self.assertEqual(response.status_code, 200)
        with workflow.database_connection(self.database) as connection:
            job = connection.execute(
                "SELECT status FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        self.assertEqual(job["status"], "complete")

    @patch("app.requests.post")
    def test_unavailable_ocr_service_marks_job_for_retry(self, post):
        job_id = self.create_job()
        post.side_effect = workflow.requests.exceptions.ConnectionError("offline")
        workflow.process_job(self.web_app, job_id)
        with workflow.database_connection(self.database) as connection:
            job = connection.execute(
                "SELECT status, error FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        self.assertEqual(job["status"], "retry")
        self.assertIn("offline", job["error"])

    def test_upload_rejects_non_image_files(self):
        response = self.client.post(
            "/api/uploads",
            data={"files": (BytesIO(b"not an image"), "notes.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("image file", response.get_json()["error"])

    @patch("app.requests.get")
    def test_dm_repository_import_is_not_submitted_twice(self, get):
        listing = Mock()
        listing.json.return_value = [{"fileName": "Application_L_Page_002.png"}]
        listing.raise_for_status.return_value = None
        download = Mock()
        download.content = b"scanned form"
        download.raise_for_status.return_value = None
        get.side_effect = [listing, download]

        list_response = self.client.get("/api/repository/files")
        self.assertEqual(list_response.get_json()["files"], ["Application_L_Page_002.png"])
        payload = {"filenames": ["Application_L_Page_002.png"]}
        first_import = self.client.post("/api/repository/import", json=payload)
        second_import = self.client.post("/api/repository/import", json=payload)

        self.assertEqual(first_import.status_code, 202)
        self.assertEqual(second_import.status_code, 202)
        self.assertEqual(len(first_import.get_json()["jobs"]), 1)
        self.assertEqual(len(second_import.get_json()["jobs"]), 1)
        self.assertEqual(get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
