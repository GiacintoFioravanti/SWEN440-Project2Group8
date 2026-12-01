import re
from datetime import datetime


FIELD_TYPES = ("text", "email", "phone", "date", "choice")
MAX_FIELDS = 50
MAX_LABEL_LENGTH = 80
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DATE_FORMATS = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%m/%d/%y",
    "%m/%d/%Y %I:%M:%S %p",
    "%m/%d/%Y %H:%M",
    "%m-%d-%Y",
    "%m-%d-%y",
    "%m.%d.%Y",
    "%B %d, %Y",
    "%B %d %Y",
    "%b %d, %Y",
    "%b %d %Y",
    "%d %B %Y",
    "%d %b %Y",
)

DEFAULT_POLL_ID = "community-poll"
DEFAULT_POLL = {
    "id": DEFAULT_POLL_ID,
    "name": "Community Poll",
    "description": "Registration form demonstrated in Project2_Introduction_student.ipynb.",
    "template": {
        "fields": [
            {"key": "first_name", "label": "First Name", "aliases": [], "required": True, "type": "text", "options": []},
            {"key": "last_name", "label": "Last Name", "aliases": [], "required": True, "type": "text", "options": []},
            {"key": "application_type", "label": "Application Type", "aliases": [], "required": True, "type": "text", "options": []},
            {"key": "address", "label": "Address", "aliases": [], "required": True, "type": "text", "options": []},
            {"key": "city", "label": "City", "aliases": [], "required": True, "type": "text", "options": []},
            {"key": "date", "label": "Date", "aliases": [], "required": False, "type": "date", "options": []},
            {"key": "email", "label": "Email", "aliases": ["E-mail"], "required": True, "type": "email", "options": []},
            {"key": "phone", "label": "Phone", "aliases": ["Phone Number"], "required": True, "type": "phone", "options": []},
            {"key": "description", "label": "Description", "aliases": [], "required": False, "type": "text", "options": []},
        ]
    },
}


class TemplateError(ValueError):
    """Raised when a poll template definition is not usable."""


def canonical_label(label):
    return re.sub(r"[^a-z0-9]", "", str(label).lower())


def slugify_key(label):
    key = re.sub(r"[^a-z0-9]+", "_", str(label).lower()).strip("_")
    if not key or not key[0].isalpha():
        key = f"field_{key}" if key else "field"
    return key[:40]


def _string_list(value, name, label):
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise TemplateError(f"{name} for â€œ{label}â€ must be a list of text values.")
    return [item.strip() for item in value if item.strip()]


def validate_template(template):
    if not isinstance(template, dict) or not isinstance(template.get("fields"), list):
        raise TemplateError("A poll template needs a list of fields.")
    raw_fields = template["fields"]
    if not raw_fields:
        raise TemplateError("Add at least one field to the poll template.")
    if len(raw_fields) > MAX_FIELDS:
        raise TemplateError(f"A poll template can have at most {MAX_FIELDS} fields.")

    fields = []
    keys = set()
    labels = {}
    for position, raw in enumerate(raw_fields, start=1):
        if not isinstance(raw, dict):
            raise TemplateError(f"Field {position} is not a valid field definition.")
        label = raw.get("label")
        if not isinstance(label, str) or not label.strip():
            raise TemplateError(f"Field {position} needs a label.")
        label = " ".join(label.split())
        if len(label) > MAX_LABEL_LENGTH:
            raise TemplateError(f"The label â€œ{label[:20]}â€¦â€ is longer than {MAX_LABEL_LENGTH} characters.")

        key = raw.get("key") or slugify_key(label)
        if not isinstance(key, str) or not KEY_PATTERN.match(key):
            raise TemplateError(
                f"The key for â€œ{label}â€ must start with a letter and use only lowercase letters, numbers, and underscores."
            )
        if key in keys:
            raise TemplateError(f"Two fields use the key â€œ{key}â€. Rename one of the labels.")
        keys.add(key)

        field_type = raw.get("type") or "text"
        if field_type not in FIELD_TYPES:
            raise TemplateError(f"â€œ{label}â€ has an unknown type. Use one of: {', '.join(FIELD_TYPES)}.")

        aliases = _string_list(raw.get("aliases"), "Aliases", label)
        options = _string_list(raw.get("options"), "Options", label)
        if field_type == "choice" and not options:
            raise TemplateError(f"Choice field â€œ{label}â€ needs at least one option.")
        if field_type != "choice":
            options = []

        for name in [label, *aliases]:
            canonical = canonical_label(name)
            if not canonical:
                raise TemplateError(f"â€œ{name}â€ must contain letters or numbers.")
            if canonical in labels and labels[canonical] != key:
                raise TemplateError(
                    f"The label â€œ{name}â€ is used by more than one field, so scanned values could not be told apart."
                )
            labels[canonical] = key

        fields.append(
            {
                "key": key,
                "label": label,
                "aliases": aliases,
                "required": bool(raw.get("required", False)),
                "type": field_type,
                "options": options,
            }
        )
    return {"fields": fields}


def field_keys(template):
    return [field["key"] for field in template["fields"]]


def label_index(template):
    index = {}
    for field in template["fields"]:
        for name in [field["label"], *field.get("aliases", [])]:
            index[canonical_label(name)] = field
    return index


def normalize_value(field, value):
    text = " ".join(str(value).split()) if value is not None else ""
    if not text:
        return "", True

    field_type = field.get("type", "text")
    if field_type == "email":
        email = text.replace(" ", "").lower()
        return (email, True) if EMAIL_PATTERN.match(email) else (text, False)

    if field_type == "phone":
        digits = re.sub(r"\D", "", text)
        if len(digits) == 10:
            return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}", True
        if len(digits) == 11 and digits.startswith("1"):
            return f"+1 {digits[1:4]}-{digits[4:7]}-{digits[7:]}", True
        return text, 7 <= len(digits) <= 15

    if field_type == "date":
        for date_format in DATE_FORMATS:
            try:
                return datetime.strptime(text, date_format).date().isoformat(), True
            except ValueError:
                continue
        return text, False

    if field_type == "choice":
        wanted = canonical_label(text)
        for option in field.get("options", []):
            if canonical_label(option) == wanted:
                return option, True
        return text, False

    return text, True


def map_to_template(pairs, template):
    """Returns (fields, unmapped, invalid) for parser (label, value) pairs."""

    index = label_index(template)
    fields = {}
    unmapped = {}
    invalid = set()
    for label, value in pairs:
        field = index.get(canonical_label(label))
        raw_value = " ".join(str(value).split()) if value is not None else ""
        if field is None:
            if raw_value and str(label).strip():
                unmapped[str(label).strip()] = raw_value
            continue
        key = field["key"]
        if fields.get(key) and not raw_value:
            continue  # an alias already supplied a value
        normalized, valid = normalize_value(field, raw_value)
        fields[key] = normalized
        if valid:
            invalid.discard(key)
        else:
            invalid.add(key)
    ordered_invalid = [key for key in field_keys(template) if key in invalid]
    return fields, unmapped, ordered_invalid


def normalize_fields(updates, template):
    by_key = {field["key"]: field for field in template["fields"]}
    return {key: normalize_value(by_key[key], value)[0] for key, value in updates.items()}


def invalid_fields(fields, template):
    return [
        field["key"]
        for field in template["fields"]
        if not normalize_value(field, fields.get(field["key"], ""))[1]
    ]


def missing_required_fields(fields, template):
    return [
        field["key"]
        for field in template["fields"]
        if field["required"] and not str(fields.get(field["key"], "")).strip()
    ]


def review_reason(missing, invalid):
    parts = []
    if missing:
        parts.append("Missing required fields: " + ", ".join(missing))
    if invalid:
        parts.append("Invalid values: " + ", ".join(invalid))
    return "; ".join(parts) or None
