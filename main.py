"""Draft a psychiatric clinical note from a completed encounter PDF.

Intended for a psychiatric nurse practitioner. Model output is a draft
for the clinician to review, edit, and sign.

Inference runs on this machine in the bundled llama.cpp engine (engine.py).
Nothing is sent to another computer. Ollama is not used.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

from pypdf.errors import PyPdfError

import engine
from note_templates import DEFAULT_TEMPLATE, TEMPLATES, get_template
from pdf_form import build_form_prompt, read_form


SYSTEM_PROMPT = (
    "You draft psychiatric clinical notes for a nurse practitioner. "
    "Use only the encounter details provided. "
    "Do not invent symptoms, history, medications, exam findings, or risk. "
    "If a detail was not provided, state that it was not documented. "
    "Write in professional clinical language. "
    "The clinician will review and sign the note."
)


@dataclass(frozen=True)
class DraftNote:
    """A drafted note, the template used, and any warning about the form."""

    text: str
    template: str
    warning: str = ""


def generate_from_prompt(user_prompt: str) -> str:
    """Send prompt text to the local model and return the draft note."""
    return engine.generate(SYSTEM_PROMPT, user_prompt)


def generate_note_from_pdf(
    source: str | Path | bytes,
    name: str | None = None,
    template: str = DEFAULT_TEMPLATE,
) -> DraftNote:
    """Read a completed fillable PDF, from a path or its bytes, and draft a note.

    template is a note template id, such as "followup" or "initial". An
    unknown id raises ValueError before the PDF is read.

    The local model cannot accept a PDF upload, so completed form fields are
    read on this machine and included in the prompt.
    """
    selected = get_template(template)
    reading = read_form(source, name, selected)
    text = generate_from_prompt(build_form_prompt(reading.entries, selected))
    return DraftNote(text=text, template=selected.id, warning=reading.warning)


def local_model_status() -> dict:
    """Describe whether the local model can draft a note, without loading it."""
    return engine.status()


def _print_status() -> None:
    """Show which engine and model would be used, and whether they were found."""
    print("Clinical note generator")
    print("Usage: python main.py path/to/encounter.pdf [--template %s]" % "|".join(sorted(TEMPLATES)))
    try:
        print(f"Engine: {engine.find_server()}")
        print(f"Model: {engine.find_model()}")
    except engine.EngineError as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(1) from exc
    print("Ready. The model loads when a note is drafted, which adds 5 to 20 seconds.")


def main(argv: list[str] | None = None) -> None:
    """Draft a note from a fillable PDF, or show local model status."""
    parser = argparse.ArgumentParser(
        description="Draft a psychiatric clinical note from a fillable encounter PDF."
    )
    parser.add_argument(
        "pdf",
        nargs="?",
        help="Path to a completed fillable encounter PDF",
    )
    parser.add_argument(
        "-t",
        "--template",
        choices=sorted(TEMPLATES),
        default=DEFAULT_TEMPLATE,
        help=f"Note template (default: {DEFAULT_TEMPLATE})",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Write the draft note to this file",
    )
    args = parser.parse_args(argv)
    if not args.pdf:
        _print_status()
        return

    pdf_path = Path(args.pdf)
    try:
        draft = generate_note_from_pdf(pdf_path, template=args.template)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(1) from exc
    except PyPdfError as exc:
        print(
            f"Could not read {pdf_path.name}. Use a completed fillable encounter form.",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc

    if draft.warning:
        print(f"Warning: {draft.warning}", file=sys.stderr)
    note = draft.text
    if args.output:
        output_path = Path(args.output)
        output_path.write_text(note + "\n", encoding="utf-8")
        print(f"Wrote {output_path}")
    print(note)


if __name__ == "__main__":
    main()
