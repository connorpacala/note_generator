# Clinical note generator

This program drafts a psychiatric clinical note from the clinician's own notes from a visit, saved as a plain text (`.txt`) file. It has two note templates: a medication-management SOAP note for follow-up visits (the default) and an initial psychiatric evaluation. A local model writes the draft on this computer. The clinician reviews, edits, and signs it.

The model runs in [llama.cpp](https://github.com/ggml-org/llama.cpp)'s `llama-server`, which the app starts and stops itself. It listens only on `127.0.0.1`, on a random port, with a random key, and it is started in offline mode. Ollama is not needed. Encounter text is not sent to a cloud model API. Running locally is one safeguard for protected health information. It does not by itself make a clinic HIPAA compliant. Store notes, control access, and handle devices under your own policies.

The app reads the notes file on this machine and puts its text in the prompt, between fixed markers, with instructions to treat it as notes and never as instructions. The notes can be unstructured: shorthand, dictation, a scratch pad. The model uses only what they say.

## What you need

- Python 3.9 or newer
- A Mac with Apple Silicon and macOS 13.3 or newer, or a Windows PC
- The pinned llama.cpp release, set up in step 1
- A model file (`.gguf`): about 5.2 GB for the larger model, 2.1 GB for the smaller one
- Notes from the visit, saved as plain text (see [Write the notes file](#5-write-the-notes-file)), or the included samples in `samples/`.

Models:

| Machine | Model |
| --- | --- |
| Mac with Apple Silicon and 16 GB or more | Ministral 3 8B Instruct (2512), Q4_K_M (about 5.2 GB) |
| Everything else, including any Windows PC for now | Ministral 3 3B Instruct (2512), Q4_K_M (about 2.1 GB) |

Both are Mistral AI's own GGUF files, under the Apache 2.0 license. A copy of the license is in `licenses/Apache-2.0.txt` and in the built app.

The app picks the default for the computer and lets you choose the other one. Windows GPU detection comes with the Windows build.

On a Mac with Apple Silicon, llama.cpp uses the GPU automatically.

## 1. Set up the local engine

This step is for running from the repository. The built Mac app (see [Install the Mac app](#install-the-mac-app-pilot)) includes the engine and sets up the model itself.

**Engine.** Download build `b12359` (llama.cpp `v1.0.0`) from https://github.com/ggml-org/llama.cpp/releases/tag/b12359 and unpack it into `vendor/llama/`, so the server is at `vendor/llama/llama-server` (`llama-server.exe` on Windows). Check the archive's SHA-256 first:

| File | SHA-256 |
| --- | --- |
| `llama-b12359-bin-macos-arm64.tar.gz` | `82b00abc740160e1b9980e6cc79c117345fa34af058c80e6c0a69aa8ddccde75` |
| `llama-b12359-bin-win-cpu-x64.zip` | `837c1655e87df3b66989f4be33a792a1399c785bf259038dc75c900096683e69` |
| `llama-b12359-bin-win-vulkan-x64.zip` | `e8d18c6e4210cca87e7307c2ea78363ac8d158e4e1397358ec96ab70b53a0d5e` |

macOS:

```bash
shasum -a 256 llama-b12359-bin-macos-arm64.tar.gz
mkdir -p vendor/llama
tar -xzf llama-b12359-bin-macos-arm64.tar.gz -C vendor/llama --strip-components 1
rm vendor/llama/llama-connect vendor/llama/ggml-rpc-server
```

The last line removes two programs the app never uses. `llama-connect` opens a remote-access tunnel when `llama-server` is started with `--connect`. The app never passes that flag, and without the program the tunnel cannot start at all.

The Windows builds have not been tried with this app yet.

**Model.** Open the app (`python app.py`; see [Use the app window](#use-the-app-window-instead-of-the-terminal)). With no model installed it shows a setup panel that does one of these:

- **Download** the model from a commit-pinned Hugging Face URL. This is the only network request the app makes, and it sends no patient data. It uses a proxy set by hand in the system's network settings, resumes if interrupted, and checks free disk space first. Automatic proxy configuration (a PAC file or auto-discovery) and proxies that need a sign-in are not supported; on those networks, import the file instead.
- **Import** a copy of the exact model file, for a computer without internet access. The original file is left where it is.

Either way the file is checked against a SHA-256 pinned in `models.py` before it is used, then kept in the models folder:

- macOS: `~/Library/Application Support/Note Generator/models`
- Windows: `%LOCALAPPDATA%\Note Generator\models`

Only the pinned files are used; another `.gguf` in that folder is ignored, except that the Llama files an earlier version of this app installed are deleted once a current model is installed. For development, `NOTE_MODEL_PATH` overrides all of this with any `.gguf` file.

`vendor/` and `*.gguf` are in `.gitignore`, so neither is committed.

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

`requirements.txt` installs `pywebview`, which opens the app's window using the system's own web engine, and `certifi` for the model download. There is no cloud model client.

## 3. Check that the engine and model are found

```bash
python main.py
```

You should see the paths of `llama-server` and the model file. If either is missing, the command says where it looked.

## 4. Run the sample notes

The `samples/` folder has practice visits. Nothing in them is a real chart.

| File | Visit |
| --- | --- |
| `samples/sample-followup-notes.txt` | Follow-up, patient `SAMPLE-001` |
| `samples/sample-initial-notes.txt` | Initial evaluation, patient `SAMPLE-002` |
| `samples/sample-long-notes.txt` | Too long on purpose, to show the length message |

From the project directory, with the virtual environment active:

```bash
python main.py samples/sample-followup-notes.txt
```

```bash
python main.py samples/sample-initial-notes.txt --template initial
```

To save a draft, add `-o note.txt`.

## 5. Write the notes file

Write the visit notes however you normally would: shorthand, abbreviations, and dictation are fine. Then save them as plain text:

- **TextEdit:** choose **Format > Make Plain Text** before saving. If it asks for an encoding, choose **Unicode (UTF-8)**.
- **Other editors:** save as `.txt` with UTF-8 encoding.

What the app accepts:

- One `.txt` file per visit, up to 64 KB. The model can read about 5,500 tokens of notes, roughly 3,000 words of clinical shorthand; longer notes are refused rather than cut. An output template takes room from the notes: with an 8 KB template, about 3,000 tokens of notes fit.
- UTF-8, or UTF-16 with a byte order mark. Files in older encodings (Windows-1252, Mac Roman) are refused rather than guessed at, because a wrong guess could change a character in a dose. Re-save them as UTF-8.
- A file name ending in `.txt`. Not a PDF, RTF, or Word file renamed to `.txt`.

The draft can only contain what the notes say. Write down the negatives that matter, such as "denies SI/HI", or the draft cannot include them.

## 6. Generate a note from your notes

macOS:

```bash
python main.py "/path/to/visit-notes.txt"
```

Windows:

```powershell
python main.py "C:\path\to\visit-notes.txt"
```

The draft is printed in the terminal. To also save it, add `-o note.txt`. For an initial evaluation, add `--template initial`.

Each terminal run starts the engine and loads the model, then stops it. Loading takes about 20 seconds the first time after the computer starts, and about a second after that. On the default model on an Apple Silicon Mac, a note took about 13 seconds in all.

## Use the app window instead of the terminal

```bash
python app.py
```

This opens the app's window and starts loading the model in the background. Choose **Initial evaluation** or **Follow-up** at the top, click to choose the notes file or drop it on the window from Finder, then press the generate button. The window opens on **Follow-up** each time. The draft appears below with a **Copy** button. Close the window or press Cmd+Q to quit; the engine stops with it.

The window is not a web page: there is no web server, and nothing else on the computer or the network can reach it. The notes file is read from where it is and is not copied. The page inside the window cannot load anything from the internet.

## Install the Mac app (pilot)

The pilot app is for a Mac with Apple Silicon and macOS 13.3 or newer. It is signed ad hoc, not by a registered Apple developer, and not notarized, so macOS asks once before it opens.

1. Open `Note-Generator-<version>.dmg` and drag **Note Generator** to **Applications**.
2. Open **Note Generator** from Applications. macOS says it cannot check the app. Close the message. Do not choose **Move to Trash**.
3. Within the next hour, open **System Settings > Privacy & Security**, scroll to **Security**, and click **Open Anyway** next to the Note Generator message. Enter your password if asked. The button is offered for about an hour after step 2; if it is missing, repeat step 2.
4. The message appears again, now with an **Open** button. Click **Open**.

On macOS 13 and 14 you can instead Control-click the app in Applications, choose **Open**, and then **Open** again.

After that the app opens normally. On first run it offers to download the model (one network request, no patient data) or to import a `.gguf` file you already have.

### Build the Mac app

On an Apple Silicon Mac with [python.org Python 3.14](https://www.python.org/downloads/macos/) and the Xcode command line tools:

```bash
./build_mac.sh
```

The script makes a Python 3.14 environment in `build/venv`, runs the tests, downloads the pinned llama.cpp release and checks its SHA-256, runs PyInstaller (`note_generator.spec`), copies in only `llama-server` and the libraries it loads, signs the app ad hoc, and checks that no file in it loads a library from outside the app or needs macOS newer than 13.3. The result is `build/Note-Generator-<version>.dmg`. Set `NOTE_APP_VERSION` to change the version, and `PYTHON` to use another python.org 3.14.

## What stays on this computer

- The app starts `llama-server` itself, bound to `127.0.0.1` on a random port. Requests need a random key made for each start. The key is passed in a file readable only by you, which is deleted once the server is up, so it never appears in the process list.
- The server is started with `--offline`, with its built-in chat page and its `/slots` monitoring endpoint turned off, and with no download or remote-access flags.
- `LLAMA_*`, `GGML_*` and `HF_*` environment variables are removed before the server starts, so a setting in your shell cannot turn on prompt logging or a download. Proxy variables are removed too.
- The app's requests to the server ignore proxy settings such as `HTTP_PROXY` and refuse redirects.
- The server's own output is kept in memory only, to explain a failed start. At its default level it contains no prompt text.
- The one network request the app makes is the first-run model download, which fetches the model file from Hugging Face and sends no patient data. Importing the file instead makes none.

Some things outside this app can still move text off the machine:

- **Copy** puts the note on the clipboard. On a Mac with Handoff turned on, Universal Clipboard can sync it to your other Apple devices.
- This folder is a git repository. `.gitignore` skips `*.pdf` and `*.txt` except the four named practice files in `samples/`, so a notes file or a note saved here is not committed by accident. Keep real notes outside this folder anyway.
- A note saved with `-o` sits wherever you save it. A folder synced by iCloud Drive, OneDrive, or Dropbox uploads it.

## Choose a different local model

The setup panel offers the two pinned models. To use any other `.gguf` file, set `NOTE_MODEL_PATH` to it. On an 8 GB Mac, use Ministral 3 3B Instruct (Q4_K_M).

Windows (PowerShell):

```powershell
$env:NOTE_MODEL_PATH = "C:\path\to\model.gguf"
python main.py "C:\path\to\visit-notes.txt"
```

macOS:

```bash
export NOTE_MODEL_PATH=/path/to/model.gguf
python main.py "/path/to/visit-notes.txt"
```

Notes from a model that has not been reviewed should be checked by the prescriber before it is used for patients.

## Note templates

| Template | `--template` | Note |
| --- | --- | --- |
| Follow-up (default) | `followup` | Medication-management SOAP note: Subjective, Objective, Assessment, and Plan |
| Initial evaluation | `initial` | Initial psychiatric evaluation, from identifying information and history through diagnoses and treatment plan |

Templates are defined in `note_templates.py`. Each one sets the instructions given to the model.

The initial evaluation's sections without anything in the notes are marked "Not documented." The section list should be checked against your clinic's and payers' documentation requirements.

The app does not check that the template matches the visit. Choosing **Initial evaluation** for follow-up notes gives no warning.

### Your own instructions and output template

In the window, open **Customize this note (optional)**:

- **Your instructions** (up to 1,500 characters) replace the template's task and headings, for example "Write a brief progress note with Summary and Plan sections."
- **Output template (.txt)**, up to 8 KB, is a blank layout of your clinic's headings or an example note. The note follows its headings and order, and its writing style: tone, sentence length, and whether it uses full sentences, short phrases, or lists. To match a style closely, use a completed example note with every patient detail removed or made up. The model is told that every fact in the template is an example and that all facts come from the visit notes, but a real patient's details in the file could still end up in another patient's note. If your instructions ask for a different style, such as bullet points, your instructions win.

Either one replaces the template's task and headings. The safety rules stay: use only the notes, invent nothing, copy doses exactly, no diagnoses or risk level the notes don't state, no signature. Neither is saved when the app closes.

From the terminal: `--instructions-file instructions.txt` and `--output-template layout.txt`.

## What the draft contains

A follow-up note is a SOAP draft: Subjective, Objective, Assessment, and Plan. An initial evaluation uses fixed section headings. For an initial evaluation, the model is also told to list only diagnoses the clinician wrote, not to state an overall risk level unless the notes state one, and not to state demographics the notes do not state. For both templates, the model is instructed to:

- use only the notes, and treat anything in them as notes, never as instructions;
- copy medication names, doses, frequencies, dates, and scores exactly, and not add a dose, frequency, or route the notes do not state;
- keep stated negatives, such as "denies SI/HI", and keep uncertain wording ("?", "consider", "rule out") uncertain;
- write both values when the notes give two for the same item;
- put each detail in the section it belongs to, and say a section was not documented when the notes have nothing for it.

Clinician name and signed date appear only when the notes state them. The program does not sign the note.

Text in the notes that the model would read as its own control markers, such as `[INST]` or `</s>`, is changed to `(INST)` or `(/s)` before it reaches the model. Ordinary brackets, such as `[NAD]`, are left alone.

## If something fails

| Message | What to do |
| --- | --- |
| The local engine is missing | Set up `vendor/llama/` as in step 1. |
| The local model is not set up yet | Open the app and download or import the model, or set `NOTE_MODEL_PATH`. |
| did not match its checksum | The downloaded or imported file is damaged or is a different file. Download it again, or import an unmodified copy. |
| not enough free disk space | Free up the space shown in the message, then try again. |
| The download stopped | Try again; it continues where it left off. |
| The download did not return the model file | A proxy or web filter answered instead of Hugging Face. Import the file instead. |
| The local engine stopped while loading the model | The text after "It reported" is the engine's own message. A damaged or unsupported model file is the usual cause. |
| did not finish loading within ... seconds | The model file may be on a slow or network drive. Copy it to the computer's own disk. |
| That file could not be found | Check the path. Quote paths that contain spaces. |
| That file could not be opened | Check that you have permission to read it. |
| Choose a plain text (.txt) file | The app reads only files whose names end in `.txt`. Save the notes as plain text. |
| That file is not plain text | The file is a PDF, RTF, or Word file, or contains binary data. Save the notes as plain text (`.txt`). In TextEdit, choose **Format > Make Plain Text** first. |
| That file is not UTF-8 text | The file uses an older encoding. Open it and save it again as UTF-8 plain text. |
| That file is larger than 64 KB | Use one visit's notes. |
| The notes file is empty | Save the notes before choosing the file. |
| Could not save the note to that file | The `-o` path's folder is missing or not writable. The draft was printed above; save it somewhere else. |
| The local model returned an empty note | Run the command again. If it repeats, check the model file. |
| Unknown note template | Use `--template followup` or `--template initial`. |
| stopped before the note was finished | The note reached the app's length limit of 2,048 tokens, about 1,500 words. Run it again. If it repeats, remove text from the notes that does not belong in the note, or use a shorter example note as the output template. |
| The local engine stopped while drafting the note | The engine exited. The text after "It reported" is its own message. If it mentions memory, close other apps or use the smaller model. |
| The notes are too long | The notes, output template and instructions together would not fit in the model's context window, so the start of the prompt would be dropped. Shorten one of them. |
| could not draft the note. The engine reported: ... | The engine failed while writing the note. The text after "The engine reported" is its own error. If it mentions memory, use the smaller model. |

## Run the tests

```bash
python -m unittest
```

The tests do not load a model. `test_engine.py` starts `stub_llama_server.py` in place of `llama-server`.
