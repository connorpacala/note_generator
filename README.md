# Clinical note generator

This program drafts a psychiatric clinical note from a completed fillable PDF. It has two note templates: a medication-management SOAP note for follow-up visits (the default) and an initial psychiatric evaluation. A local model writes the draft on this computer. The clinician reviews, edits, and signs it.

The model is [Ollama](https://ollama.com/download), listening only at `http://127.0.0.1:11434`. The app refuses any other host, so encounter text is not sent to a cloud model API. Running locally is one safeguard for protected health information. It does not by itself make a clinic HIPAA compliant. Store notes, control access, and handle devices under your own policies.

The default model is text-only, so the PDF is not uploaded. The app reads completed form fields on this machine and puts those answers in the prompt. Blank fields and unchecked boxes are omitted.

## What you need

- Python 3.9 or newer
- [Ollama](https://ollama.com/download) for Windows or macOS
- About 8 GB of free disk space for the default model
- A completed copy of the psychiatric medication-management follow-up SOAP form, or the included sample at `samples/sample-followup.pdf`. See [Note templates](#note-templates) for initial evaluations.

Memory:

| Machine | Model |
| --- | --- |
| Windows PC with a discrete GPU, or a MacBook Pro with 16 GB or more | `llama3.1:8b` (default) |
| MacBook Pro with 8 GB | `llama3.2:3b` |

On a MacBook Pro with Apple Silicon, Ollama uses the GPU automatically.

## 1. Install Ollama and the model

Install Ollama from https://ollama.com/download and leave it running. On Windows it starts from the system tray. On macOS it stays in the menu bar.

Pull the model once. This download is the model weights, not patient data.

```powershell
ollama pull llama3.1:8b
```

On an 8 GB MacBook Pro, pull the smaller model instead:

```bash
ollama pull llama3.2:3b
```

## 2. Set up Python

From the project directory:

Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

macOS:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

`requirements.txt` installs `pypdf`, which reads the form. There is no cloud model client.

## 3. Check that the local model is reachable

```powershell
python main.py
```

You should see the model name, `http://127.0.0.1:11434`, and `llama3.1:8b` in the installed list. If Ollama is not running, the command tells you to start it and pull the model.

## 4. Run the sample form

`samples/sample-followup.pdf` is a completed practice visit. The patient identifier is `SAMPLE-001`. Nothing in it is a real chart.

From the project directory, with the virtual environment active:

```powershell
python main.py samples/sample-followup.pdf
```

To save that draft:

```powershell
python main.py samples/sample-followup.pdf -o note.txt
```

The same commands work in macOS Terminal.

## 5. Fill your own PDF

Open the follow-up form, complete the visit, and save it. The blank template has no answers, and the program will stop rather than invent a note.

Checked boxes and typed text are the only input. A checked negative, such as "No suicidal ideation," is included. An unchecked box is left out.

## 6. Generate a note from your form

Windows:

```powershell
python main.py "C:\path\to\completed-form.pdf"
```

macOS:

```bash
python main.py "/path/to/completed-form.pdf"
```

The draft is printed in the terminal. To also save it:

```powershell
python main.py "C:\path\to\completed-form.pdf" -o note.txt
```

For an initial evaluation, add `--template initial`:

```powershell
python main.py "C:\path\to\completed-form.pdf" --template initial
```

The first note after a restart is slower because Ollama loads the model. Later notes are faster. On a GPU, a note is often ready in well under a minute.

## Use the upload page instead of the terminal

```bash
python gui.py
```

This opens a page in your browser at `http://127.0.0.1:8765/`. Choose **Initial evaluation** or **Follow-up** at the top, drop the completed PDF on the page or click to choose it, then press the generate button. The page opens on **Follow-up** each time. The draft appears below with a **Copy** button. Press Ctrl+C in the terminal to stop the page.

The page is served only to this computer. The uploaded PDF is read in memory and is not saved to disk. The page refuses requests from other websites and cannot load anything from the internet.

## What stays on this computer

- The model request goes only to Ollama at a loopback address. Proxy settings such as `HTTP_PROXY` are ignored for it, and redirects are refused.
- Ollama cloud models, such as names ending in `-cloud`, forward prompts to ollama.com. The app refuses them.
- Keep Ollama listening on `127.0.0.1`. If you set Ollama's server to `0.0.0.0`, other devices on your network can use your model, though they cannot see past notes.

Some things outside this app can still move text off the machine:

- **Copy** puts the note on the clipboard. On a Mac with Handoff turned on, Universal Clipboard can sync it to your other Apple devices.
- Browser extensions with access to all sites can read the upload page.
- This folder is a git repository. `.gitignore` skips `*.pdf` and `*.txt` outside `samples/`, so a completed form or a note saved here is not committed by accident. Save notes as `.txt`, or outside this folder.
- A note saved with `-o` sits wherever you save it. A folder synced by iCloud Drive, OneDrive, or Dropbox uploads it.

## Choose a different local model

`NOTE_MODEL` overrides the default `llama3.1:8b`. Pull that model with Ollama before you use it.

Windows (PowerShell):

```powershell
$env:NOTE_MODEL = "llama3.2:3b"
python main.py "C:\path\to\completed-form.pdf"
```

macOS:

```bash
export NOTE_MODEL=llama3.2:3b
python main.py "/path/to/completed-form.pdf"
```

`OLLAMA_HOST` defaults to `http://127.0.0.1:11434`. The only accepted hosts are `127.0.0.1`, `localhost`, and `::1`. A remote address is rejected, and so is `0.0.0.0`.

## Note templates

| Template | `--template` | Note |
| --- | --- | --- |
| Follow-up (default) | `followup` | Medication-management SOAP note: Subjective, Objective, Assessment, and Plan |
| Initial evaluation | `initial` | Initial psychiatric evaluation, from identifying information and history through diagnoses and treatment plan |

Templates are defined in `note_templates.py`. Each one sets the instructions given to the model and the PDF fields it knows how to label.

**The initial evaluation template does not have its own form yet.** Until an intake PDF exists, its filled fields are passed to the model under "Other", labeled with their field names, and sections without entries are marked "Not documented." The section list should be checked against your clinic's and payers' documentation requirements.

If the uploaded PDF looks like the other template's form, for example the follow-up form with **Initial evaluation** selected, the draft is still written and a warning is shown above it. In the terminal, the warning is printed before the note.

## What the draft contains

A follow-up note is a SOAP draft: Subjective, Objective, Assessment, and Plan. An initial evaluation uses fixed section headings. For an initial evaluation, the model is also told to list only diagnoses the clinician entered, not to state an overall risk level unless one was entered, and not to state demographics that were not entered. For both templates, the model is instructed to use only the completed fields, keep checked safety negatives, and say a section was not documented when nothing was entered for it. Clinician name and signed date appear only when those fields were filled in. The program does not sign the note.

## If something fails

| Message | What to do |
| --- | --- |
| Could not reach Ollama | Install Ollama, start it, and run `ollama pull llama3.1:8b`. |
| Default model is not installed yet | Run `ollama pull` for the model named in the message. |
| PDF not found | Check the path. Quote paths that contain spaces. |
| This PDF has no fillable form fields | Use the fillable form, not a flattened copy. |
| The PDF has no completed fields | Save the form after filling it. An empty template is rejected. |
| Encrypted PDFs are not supported | Remove the password, or use an unencrypted copy. |
| The model host must be a local address | Leave `OLLAMA_HOST` unset, or set it to `http://127.0.0.1:11434`. |
| The local model returned an empty note | Confirm the model is pulled, then run the command again. |
| is an Ollama cloud model | Set `NOTE_MODEL` to a downloaded model such as `llama3.1:8b`. |
| Unknown note template | Use `--template followup` or `--template initial`. |
| stopped before the note was finished | The form and note did not fit in the model's context window. Remove text that does not belong in the note, or try a larger model. |
| The form has too much text | The form would not fit in the model's context window, so the start of it would be dropped. Shorten the longest narrative fields. |
| could not draft the note. Ollama reported: ... | Ollama failed while writing the note. The text after "Ollama reported" is its own error. If it mentions memory, use a smaller model such as `llama3.2:3b`. |
| This PDF matches the ... form, but the ... template is selected | Pick the template that matches the visit and generate again, or keep the draft if the template is right. |

## Run the tests

```bash
python -m unittest
```

The tests do not call the model.
