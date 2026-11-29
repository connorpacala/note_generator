"""Read a completed fillable encounter PDF into prompt text.

The local model accepts text, not a PDF upload. Field values stay on this
machine and are placed in the prompt.
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader

from note_templates import FOLLOWUP_FORM_SECTIONS, TEMPLATES, NoteTemplate, get_template


# Kept for code that read the follow-up field table from this module.
FORM_SECTIONS = FOLLOWUP_FORM_SECTIONS


@dataclass(frozen=True)
class FormEntry:
    """One completed field from the encounter form."""

    section: str
    label: str
    value: str


@dataclass(frozen=True)
class FormReading:
    """Completed fields from one PDF, and a warning when the form looks like another template's."""

    entries: list[FormEntry]
    warning: str = ""


def known_field_names() -> set[str]:
    """Return every field name this reader knows how to label."""
    return {
        name
        for template in TEMPLATES.values()
        for _section, items in template.form_sections
        for name, _label in items
    }


def _field_names(template: NoteTemplate) -> set[str]:
    return {name for _section, items in template.form_sections for name, _label in items}


def _completed_value(field: dict | None) -> str | None:
    """Return a prompt value for a filled widget, or None when it is blank."""
    if not field:
        return None
    raw = field.get("/V")
    if raw is None:
        return None
    text = str(raw).strip()
    if text in {"", "/Off", "Off"}:
        return None
    if str(field.get("/FT")) == "/Btn":
        return "checked"
    return text


def _mismatch_warning(filled: set[str], selected: NoteTemplate) -> str:
    """Warn when most filled fields that belong to only one form belong to another template's form.

    Fields that appear on more than one form, such as a patient ID, are not counted.
    """
    names = {template.id: _field_names(template) for template in TEMPLATES.values()}
    counts = {}
    for template_id, own in names.items():
        others = set().union(*(other for other_id, other in names.items() if other_id != template_id))
        counts[template_id] = len((own - others) & filled)
    total = sum(counts.values())
    owner = max(counts, key=lambda template_id: counts[template_id])
    if owner == selected.id or counts[owner] * 2 <= total:
        return ""
    return (
        f"This PDF matches the {TEMPLATES[owner].label} form, but the "
        f"{selected.label} template is selected. Check that the template matches the visit."
    )


def read_form(
    source: str | Path | bytes,
    name: str | None = None,
    template: NoteTemplate | None = None,
) -> FormReading:
    """Return completed fields for the selected template. Blank and unchecked fields are omitted.

    Fields on the selected template's form come first, in form order. Filled
    fields from another template's form keep that form's labels. Anything else
    is listed under "Other".

    source is a file path, or the PDF bytes so an upload never touches disk.
    name labels the PDF in error messages when bytes are passed.
    """
    selected = template or get_template()
    if isinstance(source, bytes):
        pdf_label = name or "the uploaded PDF"
        reader = PdfReader(BytesIO(source))
    else:
        pdf_path = Path(source)
        if not pdf_path.is_file():
            raise FileNotFoundError(f"PDF not found: {pdf_path}")
        pdf_label = pdf_path.name
        reader = PdfReader(str(pdf_path))
    if reader.is_encrypted:
        raise ValueError(f"Encrypted PDFs are not supported: {pdf_label}")
    fields = reader.get_fields()
    if not fields:
        raise ValueError(f"This PDF has no fillable form fields: {pdf_label}")

    ordered = [selected] + [item for item in TEMPLATES.values() if item.id != selected.id]
    entries: list[FormEntry] = []
    known: set[str] = set()
    for form in ordered:
        for section, items in form.form_sections:
            for field_name, label in items:
                if field_name in known:
                    continue
                known.add(field_name)
                value = _completed_value(fields.get(field_name))
                if value:
                    entries.append(FormEntry(section, label, value))
    filled: set[str] = set()
    for field_name, field in fields.items():
        value = _completed_value(field)
        if not value:
            continue
        filled.add(field_name)
        if field_name not in known:
            entries.append(FormEntry("Other", field_name.replace("_", " "), value))
    return FormReading(entries, _mismatch_warning(filled, selected))


def read_completed_fields(
    source: str | Path | bytes,
    name: str | None = None,
    template: NoteTemplate | None = None,
) -> list[FormEntry]:
    """Return completed fields in form order. See read_form for the order and the mismatch warning."""
    return read_form(source, name, template).entries


def build_form_prompt(entries: list[FormEntry], template: NoteTemplate | None = None) -> str:
    """Turn completed form fields into the user message for the local model."""
    if not entries:
        raise ValueError("The PDF has no completed fields.")
    selected = template or get_template()
    lines = [*selected.instructions, "", "Completed form entries:"]
    current = ""
    for entry in entries:
        if entry.section != current:
            current = entry.section
            lines.append("")
            lines.append(current)
        if entry.value == "checked":
            lines.append(f"- {entry.label}")
        else:
            lines.append(f"- {entry.label}: {entry.value}")
    return "\n".join(lines)
