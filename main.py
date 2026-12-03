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

import engine
from encounter_text import build_notes_prompt, read_notes, read_notes_file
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


def generate_from_prompt(user_prompt: str) -> str:
    """Send prompt text to the local model and return the draft note."""
    return engine.generate(SYSTEM_PROMPT, user_prompt)


def generate_note_from_text(data: bytes, template: str = DEFAULT_TEMPLATE) -> DraftNote:
    """Draft a note from a notes file's bytes.

    template is a note template id, such as "followup" or "initial". An
    unknown id raises ValueError before the notes are read. Unreadable notes
    raise ValueError with a message that holds none of the file's text.
    """
    selected = get_template(template)
    notes = read_notes(data)
    text = generate_from_prompt(build_notes_prompt(notes, selected))
    return DraftNote(text=text, template=selected.id)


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
    args = parser.parse_args(argv)
    if not args.notes:
        _print_status()
        return

    notes_path = Path(args.notes)
    try:
        data = read_notes_file(notes_path)
        draft = generate_note_from_text(data, template=args.template)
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
