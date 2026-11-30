# SWEN440 Project 2 — Pollerizerizer

A small Flask application named Pollerizerizer that accepts scanned poll
forms, processes them with the course Forms Services, maps extracted data to
a poll template, and stores results and review items in SQLite.

## Run locally

```bash
cd SWEN440-Project2Group8
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open [http://127.0.0.1:5000](http://127.0.0.1:5000). Uploaded images and the
database are stored under the local `instance/` folder.

## Workflow

1. Upload PNG, JPG, TIFF, or BMP files, or import an existing image from the
   Document Management Service (DMService).
2. The app submits the image to OCRService's asynchronous
   `processfileasync` endpoint and checks `GetProcessedFile` until text is ready.
3. The text is sent to ParserService's `ReadForm` endpoint and mapped to the
   registration-form poll template demonstrated in
   `Project2_Introduction_student.ipynb`.
4. Every successfully parsed response, including partial responses, is saved
   to `poll_results`. Missing required fields are recorded on the result and
   sent to the manual review queue. Complete responses are also sampled for
   routine review at a default 10% rate.
5. Temporary service failures leave the job in `retry` status. Use **Retry** in
   the activity table after the service is available.

Open a completed form using **View / edit** in the activity table to inspect
or manually adjust extracted fields. Saving recomputes missing required fields;
forms awaiting review remain in the review queue until marked reviewed.

The template's required fields are First Name, Last Name, Application Type,
Address, City, Email, and Phone. Date and Description are optional. The
Document Management Service is used through the notebook's `listfiles` and
`downloadfile` APIs; the notebook does not define an upload endpoint, so
browser uploads are kept in the app's local document store.

## Configuration

Set `PORT` to change the local web server port. The OCR retry cadence and
quality-review sampling rate are configured in `create_app()` in `app.py`.

## Tests

Run the focused workflow tests with:

```bash
python3 -m unittest discover -s tests
```