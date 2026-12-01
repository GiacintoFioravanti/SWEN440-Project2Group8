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

1. A pollster creates a poll in **Polls & normalizer templates**. Each poll
   carries a normalizer template that lists the fields its scanned forms
   contain.
2. A data processor chooses the poll, then uploads PNG, JPG, TIFF, or BMP files
   or imports existing images from the Document Management Service (DMService).
3. The app submits each image to OCRService's asynchronous `processfileasync`
   endpoint and checks `GetProcessedFile` until text is ready.
4. The text is sent to ParserService's `ReadForm` endpoint. The parser's
   label/value pairs are mapped onto the poll's template:
   - Labels match the field label or any alias, ignoring case, spacing and
     punctuation.
   - Each value is normalized by its field type.
   - Parser fields the template doesn't define are kept as "unmapped" so a
     reviewer can see them.
5. Every parsed response, including partial ones, is saved to `poll_results`
   together with a snapshot of the template it was mapped with. Responses with
   missing required fields or invalid values go to the manual review queue.
   Clean responses are also sampled for routine review at a default 10% rate.
6. Temporary service failures leave the job in `retry` status. Use **Retry** in
   the activity table once the service is available.

To inspect or correct the extracted fields of a processed form, use
**View / edit** in the activity table. The editor shows the fields of the
form's own template, marks required and invalid fields, and lists unmapped
parser output. Saving re-normalizes the edited values and recomputes the
missing and invalid fields. Forms awaiting review stay in the review queue
until marked reviewed.

The default poll, **Community Poll**, is the registration form demonstrated in
`Project2_Introduction_student.ipynb`. Its required fields are First Name,
Last Name, Application Type, Address, City, Email, and Phone; Date and
Description are optional. Existing databases are migrated to it on start-up.

The Document Management Service is used through the notebook's `listfiles` and
`downloadfile` APIs. The notebook defines no upload endpoint, so browser
uploads are kept in the app's local document store.

## Poll normalizer templates

Templates are stored as JSON on each poll (`polls.template_json`):

```json
{
  "fields": [
    {"key": "full_name", "label": "Full Name", "aliases": ["Name"], "required": true, "type": "text", "options": []},
    {"key": "park", "label": "Favorite Park", "aliases": [], "required": true, "type": "choice", "options": ["Highland", "Genesee Valley"]}
  ]
}
```

- `key` is optional when creating a template; it's derived from the label.
- `type` sets how a value is normalized:

  | Type | Normalization |
  |---|---|
  | `text` | Whitespace collapsed |
  | `email` | Lowercased, spaces removed |
  | `phone` | 10 or 11 digits formatted as `585-555-0100` |
  | `date` | Common US and long formats converted to ISO `YYYY-MM-DD` |
  | `choice` | Matched to one of `options` |

  Values that can't be normalized are flagged as invalid.
- A label or alias can belong to only one field.

API: `GET /api/polls`, `GET /api/polls/<id>`, `POST /api/polls`,
`PUT /api/polls/<id>`. Uploads accept a `poll_id` form field, and repository
imports accept `poll_id` in the JSON body. Without one, the default poll is
used.

## Scope

This prototype covers the poll creation form, the form processing portal, and
the image processor from the Pollerizerizer architecture. Accounts and roles,
the online poll, the audio processor, and the result portal are not
implemented.

## Configuration

Set `PORT` to change the local web server port. The OCR retry cadence and
quality-review sampling rate are configured in `create_app()` in `app.py`.

## Tests

Run the focused workflow tests with:

```bash
python3 -m unittest discover -s tests
```