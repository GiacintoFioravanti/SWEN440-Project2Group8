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

    def create_job(self, filename="form.png", poll_id=None):
        job_id = "test-job"
        stored_path = os.path.join(self.uploads, filename)
        with open(stored_path, "wb") as image_file:
            image_file.write(b"image")
        with workflow.database_connection(self.database) as connection:
            connection.execute(
                """
                INSERT INTO jobs
                (id, filename, storage_path, source, poll_id, status, created_at, updated_at)
                VALUES (?, ?, ?, 'upload', ?, 'queued', 'now', 'now')
                """,
                (job_id, filename, stored_path, poll_id),
            )
        return job_id

    def create_park_poll(self, **overrides):
        payload = {
            "name": "Park Survey",
            "description": "Visitor feedback card",
            "template": {
                "fields": [
                    {"label": "Full Name", "aliases": ["Name"], "required": True},
                    {
                        "label": "Favorite Park",
                        "type": "choice",
                        "options": ["Highland", "Genesee Valley"],
                        "required": True,
                    },
                    {"label": "Phone", "type": "phone"},
                    {"label": "Visit Date", "type": "date"},
                ]
            },
        }
        payload.update(overrides)
        response = self.client.post("/api/polls", json=payload)
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()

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

    @staticmethod
    def raw_parser_payload(fields):
        return {
            "allFields": [
                {"fieldName": label, "fieldValue": value}
                for label, value in fields.items()
            ]
        }

    @patch("app.requests.get")
    @patch("app.requests.post")
    def run_successful_job(self, parser_payload, post, get, poll_id=None):
        job_id = self.create_job(poll_id=poll_id)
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

    @patch("app.requests.get")
    @patch("app.requests.post")
    def test_multiple_uploaded_forms_are_routed_by_completeness_and_report_detection_accuracy(self, post, get):
        upload_response = self.client.post(
            "/api/uploads",
            data={
                "files": [
                    (BytesIO(b"complete image"), "complete.png"),
                    (BytesIO(b"one missing field"), "missing-email.png"),
                    (BytesIO(b"multiple missing fields"), "missing-email-phone.png"),
                ]
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(upload_response.status_code, 202)
        jobs = upload_response.get_json()["jobs"]
        self.assertEqual(len(jobs), 3)

        responses = []
        for _ in range(3):
            submit_response = Mock()
            submit_response.json.return_value = {"_outputFilePath": f"form-{len(responses)}.txt"}
            submit_response.raise_for_status.return_value = None
            responses.append(submit_response)

        parser_responses = []
        parser_payloads = [
            self.parser_payload(),
            self.parser_payload(**{"Email": ""}),
            self.parser_payload(**{"Email": "", "Phone": ""}),
        ]
        for payload in parser_payloads:
            parser_response = Mock()
            parser_response.json.return_value = payload
            parser_response.raise_for_status.return_value = None
            parser_responses.append(parser_response)

        post.side_effect = [
            responses[0],
            parser_responses[0],
            responses[1],
            parser_responses[1],
            responses[2],
            parser_responses[2],
        ]
        result_response = Mock()
        result_response.json.return_value = {"_fileReady": True, "_fileData": "OCR text"}
        result_response.raise_for_status.return_value = None
        get.return_value = result_response

        for job in jobs:
            workflow.process_job(self.web_app, job["id"])

        with workflow.database_connection(self.database) as connection:
            job_rows = connection.execute(
                """
                SELECT j.id, j.filename, j.status, j.missing_fields_json,
                       j.invalid_fields_json
                FROM jobs j
                ORDER BY j.filename
                """
            ).fetchall()
            review_rows = connection.execute(
                "SELECT job_id, reason FROM review_queue"
            ).fetchall()

        job_results = {}
        for row in job_rows:
            job_results[row["filename"]] = {
                "status": row["status"],
                "missing_fields": json.loads(row["missing_fields_json"]),
                "invalid_fields": json.loads(row["invalid_fields_json"]),
            }

        self.assertEqual(job_results["complete.png"]["status"], "complete")
        self.assertEqual(job_results["complete.png"]["missing_fields"], [])
        self.assertEqual(job_results["missing-email.png"]["status"], "needs_review")
        self.assertEqual(job_results["missing-email.png"]["missing_fields"], ["email"])
        self.assertEqual(job_results["missing-email-phone.png"]["status"], "needs_review")
        self.assertEqual(
            job_results["missing-email-phone.png"]["missing_fields"],
            ["email", "phone"],
        )

        reviewed_job_ids = {row["job_id"] for row in review_rows}
        incomplete_job_ids = {
            row["id"]
            for row in job_rows
            if json.loads(row["missing_fields_json"]) or json.loads(row["invalid_fields_json"])
        }
        correctly_identified = incomplete_job_ids & reviewed_job_ids
        detection_percentage = (
            len(correctly_identified) / len(incomplete_job_ids) * 100
            if incomplete_job_ids
            else 100.0
        )

        summary = {
            "forms": job_results,
            "incomplete_forms": len(incomplete_job_ids),
            "correctly_identified_for_manual_review": len(correctly_identified),
            "incorrectly_identified_as_complete": len(incomplete_job_ids - correctly_identified),
            "incomplete_detection_percentage": detection_percentage,
        }
        self.assertEqual(len(review_rows), 2)
        self.assertEqual(len(correctly_identified), 2)
        self.assertEqual(detection_percentage, 100.0)
        print(json.dumps(summary, indent=2))

    @patch("app.requests.get")
    @patch("app.requests.post")
    def test_50_uploaded_forms_with_varying_completeness_are_routed_and_measured(self, post, get):
        upload_specs = []
        parser_payloads = []

        for index in range(50):
            if index < 17:
                filename = f"complete-{index + 1:02d}.png"
                upload_specs.append((BytesIO(f"complete form {index + 1}".encode()), filename))
                parser_payloads.append(self.parser_payload())
            elif index < 34:
                missing_label = ("Email", "Phone", "City", "Address")[index % 4]
                filename = f"missing-one-{index + 1:02d}.png"
                upload_specs.append((BytesIO(f"one missing field {index + 1}".encode()), filename))
                parser_payloads.append(self.parser_payload(**{missing_label: ""}))
            else:
                missing_labels = (
                    ("Email", "Phone"),
                    ("First Name", "Last Name"),
                    ("Address", "City", "Phone"),
                    ("Application Type", "Email", "Phone"),
                )[index % 4]
                filename = f"missing-multiple-{index + 1:02d}.png"
                upload_specs.append((BytesIO(f"multiple missing fields {index + 1}".encode()), filename))
                parser_payloads.append(
                    self.parser_payload(**{label: "" for label in missing_labels})
                )

        upload_response = self.client.post(
            "/api/uploads",
            data={"files": upload_specs},
            content_type="multipart/form-data",
        )
        self.assertEqual(upload_response.status_code, 202)
        jobs = upload_response.get_json()["jobs"]
        self.assertEqual(len(jobs), 50)

        post_responses = []
        for index in range(50):
            submit_response = Mock()
            submit_response.json.return_value = {"_outputFilePath": f"batch-form-{index}.txt"}
            submit_response.raise_for_status.return_value = None

            parser_response = Mock()
            parser_response.json.return_value = parser_payloads[index]
            parser_response.raise_for_status.return_value = None

            post_responses.extend([submit_response, parser_response])
        post.side_effect = post_responses

        result_response = Mock()
        result_response.json.return_value = {"_fileReady": True, "_fileData": "OCR text"}
        result_response.raise_for_status.return_value = None
        get.return_value = result_response

        for job in jobs:
            workflow.process_job(self.web_app, job["id"])

        with workflow.database_connection(self.database) as connection:
            job_rows = connection.execute(
                """
                SELECT id, filename, status, missing_fields_json, invalid_fields_json
                FROM jobs
                ORDER BY filename
                """
            ).fetchall()
            review_rows = connection.execute(
                "SELECT job_id, reason FROM review_queue"
            ).fetchall()

        complete_results = []
        missing_one_results = []
        missing_multiple_results = []
        incomplete_job_ids = set()
        reviewed_job_ids = {row["job_id"] for row in review_rows}

        for row in job_rows:
            missing = json.loads(row["missing_fields_json"])
            invalid = json.loads(row["invalid_fields_json"])
            result = {
                "filename": row["filename"],
                "status": row["status"],
                "missing_fields": missing,
                "invalid_fields": invalid,
            }
            if row["filename"].startswith("complete-"):
                complete_results.append(result)
            elif row["filename"].startswith("missing-one-"):
                missing_one_results.append(result)
            else:
                missing_multiple_results.append(result)

            if missing or invalid:
                incomplete_job_ids.add(row["id"])

        correctly_identified = incomplete_job_ids & reviewed_job_ids
        detection_percentage = (
            len(correctly_identified) / len(incomplete_job_ids) * 100
            if incomplete_job_ids
            else 100.0
        )

        self.assertEqual(len(complete_results), 17)
        self.assertTrue(all(result["status"] == "complete" for result in complete_results))
        self.assertTrue(all(result["missing_fields"] == [] for result in complete_results))

        self.assertEqual(len(missing_one_results), 17)
        self.assertTrue(all(result["status"] == "needs_review" for result in missing_one_results))
        self.assertTrue(all(len(result["missing_fields"]) == 1 for result in missing_one_results))

        self.assertEqual(len(missing_multiple_results), 16)
        self.assertTrue(
            all(result["status"] == "needs_review" for result in missing_multiple_results)
        )
        self.assertTrue(
            all(len(result["missing_fields"]) >= 2 for result in missing_multiple_results)
        )

        summary = {
            "total_uploads": 50,
            "complete_forms": len(complete_results),
            "forms_missing_one_field": len(missing_one_results),
            "forms_missing_multiple_fields": len(missing_multiple_results),
            "incomplete_forms": len(incomplete_job_ids),
            "correctly_sent_to_manual_review": len(correctly_identified),
            "missed_incomplete_forms": len(incomplete_job_ids - correctly_identified),
            "incomplete_detection_percentage": round(detection_percentage, 2),
        }

        self.assertEqual(len(review_rows), 33)
        self.assertEqual(len(correctly_identified), 33)
        self.assertEqual(detection_percentage, 100.0)
        print(json.dumps(summary, indent=2))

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

    def fetch_job(self, job_id):
        response = self.client.get("/api/jobs")
        return next(job for job in response.get_json() if job["id"] == job_id)

    def test_default_poll_is_seeded(self):
        polls = self.client.get("/api/polls").get_json()
        self.assertEqual(len(polls), 1)
        self.assertTrue(polls[0]["is_default"])
        self.assertEqual(polls[0]["id"], workflow.DEFAULT_POLL_ID)
        keys = [field["key"] for field in polls[0]["template"]["fields"]]
        self.assertIn("email", keys)

    def test_custom_poll_template_maps_aliases_and_normalizes_values(self):
        poll = self.create_park_poll()
        job_id = self.run_successful_job(
            self.raw_parser_payload(
                {
                    "NAME": " Ada  Lovelace ",
                    "favorite park": "highland",
                    "Phone": "(585) 555-0100",
                    "Visit Date": "10/12/2025",
                    "Extra Notes": "loved it",
                }
            ),
            poll_id=poll["id"],
        )

        job = self.fetch_job(job_id)
        self.assertEqual(job["status"], "complete")
        self.assertEqual(job["poll_name"], "Park Survey")
        self.assertEqual(
            job["data"],
            {
                "full_name": "Ada Lovelace",
                "favorite_park": "Highland",
                "phone": "585-555-0100",
                "visit_date": "2025-10-12",
            },
        )
        self.assertEqual(job["unmapped"], {"Extra Notes": "loved it"})
        self.assertEqual(job["invalid_fields"], [])
        self.assertEqual(
            [field["key"] for field in job["template"]["fields"]],
            ["full_name", "favorite_park", "phone", "visit_date"],
        )

    def test_values_that_do_not_match_field_type_are_sent_to_review(self):
        poll = self.create_park_poll()
        job_id = self.run_successful_job(
            self.raw_parser_payload(
                {"Full Name": "Ada", "Favorite Park": "Seneca", "Visit Date": "someday"}
            ),
            poll_id=poll["id"],
        )

        job = self.fetch_job(job_id)
        self.assertEqual(job["status"], "needs_review")
        self.assertEqual(job["invalid_fields"], ["favorite_park", "visit_date"])
        self.assertEqual(job["data"]["favorite_park"], "Seneca")
        review = self.client.get("/api/reviews").get_json()[0]
        self.assertIn("Invalid values: favorite_park, visit_date", review["reason"])

    def test_fixing_invalid_values_clears_them(self):
        job_id = self.run_successful_job(self.parser_payload(**{"Email": "ada at example"}))
        self.assertEqual(self.fetch_job(job_id)["invalid_fields"], ["email"])

        response = self.client.put(
            f"/api/results/{job_id}", json={"data": {"email": " ADA@Example.com "}}
        )

        body = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["invalid_fields"], [])
        self.assertEqual(body["data"]["email"], "ada@example.com")
        self.client.post(f"/api/reviews/{job_id}/complete")
        self.assertEqual(self.fetch_job(job_id)["status"], "complete")

    def test_poll_template_validation_rejects_unusable_definitions(self):
        cases = [
            ({"fields": []}, "at least one field"),
            ({"fields": [{"label": "Park", "type": "choice"}]}, "needs at least one option"),
            ({"fields": [{"label": "Name"}, {"label": "Phone", "aliases": ["name"]}]}, "more than one field"),
            ({"fields": [{"label": "Name", "type": "colour"}]}, "unknown type"),
        ]
        for template, message in cases:
            with self.subTest(message=message):
                response = self.client.post(
                    "/api/polls", json={"name": "Broken", "template": template}
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, response.get_json()["error"])

    def test_poll_names_must_be_unique(self):
        self.create_park_poll()
        response = self.client.post(
            "/api/polls",
            json={"name": "park survey", "template": {"fields": [{"label": "Name"}]}},
        )
        self.assertEqual(response.status_code, 409)

    def test_upload_uses_selected_poll_and_rejects_unknown_poll(self):
        poll = self.create_park_poll()
        accepted = self.client.post(
            "/api/uploads",
            data={"files": (BytesIO(b"image"), "card.png"), "poll_id": poll["id"]},
            content_type="multipart/form-data",
        )
        rejected = self.client.post(
            "/api/uploads",
            data={"files": (BytesIO(b"image"), "card.png"), "poll_id": "missing"},
            content_type="multipart/form-data",
        )
        default = self.client.post(
            "/api/uploads",
            data={"files": (BytesIO(b"image"), "form.png")},
            content_type="multipart/form-data",
        )

        self.assertEqual(accepted.status_code, 202)
        self.assertEqual(accepted.get_json()["jobs"][0]["poll_id"], poll["id"])
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(default.get_json()["jobs"][0]["poll_id"], workflow.DEFAULT_POLL_ID)

    def test_saved_results_keep_the_template_they_were_processed_with(self):
        poll = self.create_park_poll()
        job_id = self.run_successful_job(
            self.raw_parser_payload({"Full Name": "Ada", "Favorite Park": "Highland"}),
            poll_id=poll["id"],
        )
        update = self.client.put(
            f"/api/polls/{poll['id']}",
            json={"name": "Park Survey", "template": {"fields": [{"label": "Zip Code"}]}},
        )
        self.assertEqual(update.status_code, 200)

        old_key = self.client.put(
            f"/api/results/{job_id}", json={"data": {"favorite_park": "Genesee Valley"}}
        )
        new_key = self.client.put(f"/api/results/{job_id}", json={"data": {"zip_code": "14623"}})

        self.assertEqual(old_key.status_code, 200)
        self.assertEqual(old_key.get_json()["data"]["favorite_park"], "Genesee Valley")
        self.assertEqual(new_key.status_code, 400)

    def test_field_values_are_normalized_by_type(self):
        cases = [
            ({"type": "date"}, "March 4, 2025", ("2025-03-04", True)),
            ({"type": "date"}, "7/24/1983 12:00:00 AM", ("1983-07-24", True)),
            ({"type": "date"}, "2025-13-40", ("2025-13-40", False)),
            ({"type": "phone"}, "1 (585) 555 0100", ("+1 585-555-0100", True)),
            ({"type": "phone"}, "12", ("12", False)),
            ({"type": "email"}, "Ada @Example.COM", ("ada@example.com", True)),
            ({"type": "choice", "options": ["Genesee Valley"]}, "genesee-valley", ("Genesee Valley", True)),
            ({"type": "text"}, "  two   words ", ("two words", True)),
            ({"type": "email"}, "", ("", True)),
        ]
        for field, raw, expected in cases:
            with self.subTest(field=field, raw=raw):
                self.assertEqual(workflow.poll_templates.normalize_value(field, raw), expected)


class MigrationTests(unittest.TestCase):
    def test_database_from_before_poll_templates_is_upgraded(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database = os.path.join(temp_dir, "old.sqlite3")
            with workflow.database_connection(database) as connection:
                connection.executescript(
                    """
                    CREATE TABLE jobs (
                        id TEXT PRIMARY KEY, filename TEXT NOT NULL, storage_path TEXT NOT NULL,
                        source TEXT NOT NULL, source_ref TEXT UNIQUE, status TEXT NOT NULL,
                        data_json TEXT NOT NULL DEFAULT '{}',
                        missing_fields_json TEXT NOT NULL DEFAULT '[]', error TEXT,
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                    );
                    CREATE TABLE poll_results (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL UNIQUE,
                        data_json TEXT NOT NULL, missing_fields_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    INSERT INTO jobs (id, filename, storage_path, source, status, data_json, created_at, updated_at)
                    VALUES ('old', 'form.png', 'form.png', 'upload', 'complete', '{"email": "a@b.co"}', 'now', 'now');
                    INSERT INTO poll_results (job_id, data_json, missing_fields_json, created_at)
                    VALUES ('old', '{"email": "a@b.co"}', '[]', 'now');
                    """
                )

            web_app = workflow.create_app(
                {
                    "TESTING": True,
                    "DATABASE": database,
                    "UPLOAD_FOLDER": os.path.join(temp_dir, "uploads"),
                    "BACKGROUND_PROCESSING": False,
                }
            )
            client = web_app.test_client()
            job = client.get("/api/jobs").get_json()[0]
            edit = client.put("/api/results/old", json={"data": {"city": "Rochester"}})

            self.assertEqual(job["poll_id"], workflow.DEFAULT_POLL_ID)
            self.assertEqual(job["template"]["fields"][0]["key"], "first_name")
            self.assertEqual(edit.status_code, 200)
            web_app.extensions["job_executor"].shutdown()


if __name__ == "__main__":
    unittest.main()
