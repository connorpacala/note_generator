"""Draft a psychiatric clinical note from a plain-text file of encounter notes.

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
from typing import Optional

import engine
from encounter_text import (
    build_notes_prompt,
    clean_custom_prompt,
    read_layout,
    read_instructions_file,
    read_layout_file,
    read_notes,
    read_notes_file,
    strip_layout_lines,
)
from note_templates import DEFAULT_TEMPLATE, TEMPLATES, get_template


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
    """A drafted note and the template used."""

    text: str
    template: str
    custom: bool = False


def generate_from_prompt(user_prompt: str) -> str:
    """Send prompt text to the local model and return the draft note."""
    return engine.generate(SYSTEM_PROMPT, user_prompt)


def generate_note_from_text(
    data: bytes,
    template: str = DEFAULT_TEMPLATE,
    custom_prompt: Optional[str] = None,
    layout: Optional[bytes] = None,
) -> DraftNote:
    """Draft a note from a notes file's bytes.

    template is a note template id, such as "followup" or "initial". An
    unknown id raises ValueError before the notes are read. Unreadable notes
    raise ValueError with a message that holds none of the file's text.

    custom_prompt is the clinician's own instructions and layout an output
    template file's bytes. Either one replaces the template's task and
    headings; the safeguards stay. DraftNote.custom says whether either was used.
    """
    selected = get_template(template)
    custom_text = clean_custom_prompt(custom_prompt)
    layout_text = read_layout(layout) if layout is not None else None
    notes = read_notes(data)
    prompt = build_notes_prompt(notes, selected, custom_text=custom_text, layout=layout_text)
    text = generate_from_prompt(prompt)
    if layout_text:
        # The model sometimes repeats the layout's delimiter lines around the note.
        text = strip_layout_lines(text)
    return DraftNote(text=text, template=selected.id, custom=bool(custom_text or layout_text))


def local_model_status() -> dict:
    """Describe whether the local model can draft a note, without loading it."""
    return engine.status()


def _print_status() -> None:
    """Show which engine and model would be used, and whether they were found."""
    print("Clinical note generator")
    print("Usage: python main.py path/to/notes.txt [--template %s]" % "|".join(sorted(TEMPLATES)))
    try:
        print(f"Engine: {engine.find_server()}")
        print(f"Model: {engine.find_model()}")
    except engine.EngineError as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(1) from exc
    print("Ready. The model loads when a note is drafted, which adds 5 to 20 seconds.")


def main(argv: list[str] | None = None) -> None:
    """Draft a note from a notes file, or show local model status."""
    parser = argparse.ArgumentParser(
        description="Draft a psychiatric clinical note from a plain-text file of encounter notes."
    )
    parser.add_argument(
        "notes",
        nargs="?",
        help="Path to a plain-text (.txt) file of encounter notes",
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
    parser.add_argument(
        "--instructions-file",
        help="A .txt file of your own instructions; replaces the template's task and headings",
    )
    parser.add_argument(
        "--output-template",
        help="A .txt layout or example note for the note's headings and writing style",
    )
    args = parser.parse_args(argv)
    if not args.notes:
        _print_status()
        return

    notes_path = Path(args.notes)
    try:
        data = read_notes_file(notes_path)
        custom_prompt = read_instructions_file(Path(args.instructions_file)) if args.instructions_file else None
        layout = read_layout_file(Path(args.output_template)) if args.output_template else None
        draft = generate_note_from_text(
            data, template=args.template, custom_prompt=custom_prompt, layout=layout
        )
    except (ValueError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(1) from exc

    # Printed first, so a failed save below never loses the draft.
    print(draft.text)
    if args.output:
        output_path = Path(args.output)
        try:
            output_path.write_text(draft.text + "\n", encoding="utf-8")
        except OSError as exc:
            # Not str(exc): an OSError's text names the file's full path.
            print("Could not save the note to that file. The draft is printed above.", file=sys.stderr)
            raise SystemExit(1) from exc
        print(f"Wrote {output_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
