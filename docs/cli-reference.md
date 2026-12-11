# CLI Reference

```
python main.py [--show-config | --list-models]
python main.py <netid> <command> [options]
python main.py settings <subcommand>
python main.py webui <subcommand>
```

`<netid>` is the university username of whoever's API key and budget the command should use — `jh43`, not `Jeff Heller`. It's letters and digits only, and case doesn't matter. See [Configuration → Why netIDs](configuration.md#why-netids).

`settings` and `webui` don't take a netID, since you need them precisely when nobody is configured yet.

Nothing has to be activated first. `main.py` finds the environment `start.py`
built in `.venv` and runs itself in it, so `python3 main.py …` works from a
plain terminal — including on the older Python a Mac ships with. Activating
that environment yourself also works and changes nothing.


If you'd rather not use the command line at all, `python3 start.py` sets everything up and opens the web interface instead. See the [README](../README.md).

---

## Global flags

These work on any command.

| Flag | Description |
|------|-------------|
| `--verbose` | Print detailed logging about what the sandbox is doing |
| `--debug-api` | Log the raw request and response payloads — useful when a provider returns an error that doesn't explain itself |

Both are accepted before or after the command (`main.py --verbose jh43 translate …` and `main.py jh43 translate … --verbose` are the same).

---

## Global commands

These don't need a netID.

### `--show-config`

Print everyone configured, their data-file paths, whether those files exist, and every optional setting (and whether it's set — never its value). Makes no API calls.

```bash
python main.py --show-config
```

### `--list-models`

Print every model in the catalog with its pricing and capability flags.

```bash
python main.py --list-models
```

---

## `settings` — the things a text editor cannot do

There is no command for changing a setting. Settings live in two files, and you
change them by opening those files — or, if you would rather not, on the web
interface's **Settings** page, which can reach all of them:

| File | Holds |
|---|---|
| `settings.toml` in your settings location | who uses this installation, their API keys, alternate endpoints, web-interface secrets, external usage sources |
| `preferences.toml` beside it | every adjustable setting each plugin ships, listed for you and commented out — uncomment a line to take it over |

The Settings page's **Preferences** tab edits `preferences.toml` for you, checking each value before it is saved — see [Adjusting your preferences in the browser](configuration.md#adjusting-your-preferences-in-the-browser).

The commands below are the ones that survive that rule, because each does
something opening a file cannot.

```bash
python main.py settings setup                     # make those files in the first place
python main.py settings add-professor             # asks for netID, name, and keys at a hidden prompt
python main.py settings add-professor --netid jh43 --name "Jeff Heller"
python main.py settings list                      # which optional values are set — never their values
python main.py settings export-shared             # build a settings file for a group to follow
python main.py settings export-shared --from /path/to/shared-settings.toml
python main.py settings model-quirks              # what models have been found to refuse
python main.py settings model-quirks gpt-4o       # forget one, so it is worked out again
python main.py settings test-model                # find out what every model can do, by asking it
python main.py settings test-model gpt-5.1        # or just the one
python main.py settings update-pricing           # fetch today's price for every model
python main.py settings update-catalog           # prices, tests, and removal of models that no longer exist
```

**Why each one is here.** `setup` makes the files, so there is nothing to edit
until it has run. `add-professor` takes API keys at a hidden prompt, so they
never reach your shell history or a process listing — typing a key as part of a
command would leave it in both. `list` says *whether* a secret is set without
printing it, which reading the file does not do. `export-shared` gathers every
installed plugin's settings and the explanations their authors wrote, and builds
a file from them. `test-model` and `model-quirks` find things out from a
provider and write the answers down; that is not a setting anyone could have
known to type.

Two settings are not typed at all, because their value is not something a person
should choose:

```bash
python main.py webui set-passphrase        # asked twice, hidden, then hashed
python main.py webui set-session-secret    # generated; replacing it signs everyone out
```

A passphrase is stored as a bcrypt hash, so there is no hand-editing it. A
session secret only has to be long and unguessable, so it is generated rather
than invented.

| Subcommand | What it does |
|------------|--------------|
| `setup` | Chooses where the sandbox keeps your files and creates the starting files there. Runs on its own the first time you use a copy that hasn't been set up. |
| `add-professor` | Adds someone. Prompts for anything not passed as a flag. |
| `remove-professor <netid>` | Removes someone, after confirming. Their conversations, spending history and any shared folder are kept; only an empty conversations folder is tidied away. |
| `list` | Lists every optional setting and whether it's currently set. |
| `set <dotted.path>` | Sets one value, prompting for it. Add `--generate` for a random secret. |
| `unset <dotted.path>` | Removes one value. |
| `model-quirks [model]` | Shows what parts of a request each model has been found to refuse, and when. Name a model to forget its notes, so those parts are tried once more — useful when a provider has since started accepting something. Costs one failed request at worst: if it is still refused, that is noted again. Quirks written into `model_catalog.json` by hand are left alone. See [Configuration](configuration.md#when-a-model-turns-part-of-a-request-down). |
| `update-pricing` | Fetches today's price for every catalog model that came from PortKey and saves it. A model that can't be priced this time keeps its old price. Models on your own endpoints or a local server are never asked about. |
| `update-catalog` | One step to bring the whole catalog up to date: runs `update-pricing`, then `test-model` on every model (four at a time), and removes any the provider says no longer exist. `--professor` says whose key to test with. The web interface's Settings page has matching **Test all** and **Update pricing** buttons. |
| `test-model [model]` | Finds out what a model can do by trying it — whether it can read images, what it wants the response-length setting called, which label it expects on an opening instruction, and whether it accepts being told how varied its wording should be — then saves the answers. This happens on its own when a model is added; run it by hand to check a model again, or with no model named to go through the whole catalog. Sends a few one-token requests per model, billed to the key used; `--professor` says whose when more than one person is set up. Anything it can't settle is left as it was and reported, never guessed. |
| `export-shared` | Writes a draft settings file for a group to follow — every setting the sandbox and its plugins have, commented out, with each author's explanation. `--output` chooses where; `--from` carries decisions across from a file already in use and marks anything new since. You place the result yourself. The web interface can produce the same file — **Settings → Shared settings → Download a shared settings draft** — so neither the person maintaining it nor the members need a terminal. See [Configuration](configuration.md#setting-up-a-shared-file-for-a-group). |

API keys and other secrets are always typed at a hidden prompt, never accepted as a flag, so they can't end up in shell history or be read by another process listing running commands.

See [Configuration](configuration.md#settingstoml--this-installations-private-configuration) for the file this writes and every value it accepts.

---

## `webui` — the browser interface

```bash
python main.py webui serve                    # start it, then open http://127.0.0.1:8000
python main.py webui serve --host 0.0.0.0     # reachable from other devices
python main.py webui serve --port 8080
python main.py webui setup                    # do first-time setup in a browser
python main.py webui set-passphrase           # set the unlock passphrase
```

| Subcommand | What it does |
|------------|--------------|
| `serve` | Starts the server. `--host` defaults to `127.0.0.1` (this computer only), `--port` to `8000`. Leave the terminal open; Ctrl-C stops it. While it is on this computer only, open it as `http://127.0.0.1:8000` or `http://localhost:8000`: any other address is refused, so a website can't reach it by pointing its own name at your computer. |
| `setup` | Serves a single setup page on this computer only, and stops as soon as you've answered it. `start.py` offers this as an alternative to answering at the terminal. |
| `set-passphrase` | Sets the passphrase that unlocks the web interface, at a hidden prompt. Only the hash is stored. |

Serving on anything other than `127.0.0.1` **requires** a passphrase — without one, anyone who can reach the port could read every conversation and spend every configured budget. The server refuses to start in that combination and says so.

---

## `usage` — token reporting

### `usage report [YYYY-MM] [--all-time]`

| Form | Output |
|------|--------|
| `usage report` | This month, plus budget status |
| `usage report --all-time` | The above, plus totals across every archived month |
| `usage report 2025-07` | One archived month |

```bash
python main.py jh43 usage report
python main.py jh43 usage report --all-time
python main.py jh43 usage report 2025-07
```

### `usage months`

List every archived month for that person.

```bash
python main.py jh43 usage months
```

### `usage daily [YYYY-MM-DD]`

Usage for a single day; today if no date is given.

```bash
python main.py jh43 usage daily
python main.py jh43 usage daily 2026-03-01
```

### `usage sources` — folders kept somewhere else

Lists every folder this installation reads someone's work from, and who each
belongs to. See [Configuration → Somebody's folder somewhere
else](configuration.md#somebodys-folder-somewhere-else).

```bash
python main.py jh43 usage sources list
```

A folder belongs to the person whose work it holds, so it is set on them — on
the web interface's **Settings** page, beside their name, or by adding two lines
to their table in `settings.toml`:

```toml
[professors.jh43]
name = "Jeff Heller"
key = "..."
usage_path = "/path/to/their/data"
usage_mode = "read-only"   # or "shared-write"
```

`read-only` adds what is already in that folder to their spending and never
changes it. `shared-write` makes it their folder: what each call cost and their
conversations both go in it, so several computers sharing one folder keep one
running total and one set of conversations. Use it only where work is genuinely
done under that person's key.

---

## `prompt` — a freeform question

Send a prompt to the AI model with no translation or OCR framing around it. Text is typed interactively and finished with `---` on a line of its own.

```bash
python main.py jh43 prompt [options]
```

| Flag | Description |
|------|-------------|
| `-s`, `--system` | Ask for a system prompt first, then the user prompt |
| `-o <path>`, `--output <path>` | Save the response to a file |
| `-m <model>` | Model to use — see [Specifying models](#specifying-models) |
| `-t <float>` | How varied the wording is, 0.0–2.0 |
| `-T <float>` | Another way of controlling variety, 0.0–1.0 |
| `-M <int>` or `-M max` | Longest response to accept |
| `--dry-run` | Show the prompts without calling the API |

```bash
python main.py jh43 prompt
python main.py jh43 prompt -s
python main.py jh43 prompt -o response.txt
python main.py jh43 prompt -m gpt-4o-mini
python main.py jh43 prompt -s --dry-run
```

---

## `translate` — document translation

Translate a document from one language into another. Provided by the `translation` plugin, and extended by `translation-ea` for East Asian languages if that's installed.

```bash
python main.py jh43 translate <language-pair> [options]
```

**Language pair:** `source-target`, e.g. `jp-en`, `zh-en`, `en-jp`. Which codes exist depends on which plugins are installed — `python main.py --help` lists the registered ones.

**A language that isn't listed:** type its name after `other:` — `other:Latin`. It works on either side of a pair and on `transcribe`, and the web interface's language boxes offer the same thing as **Other (type its name)…** at the end of the list. Put quotes around a name with a space.

```bash
python main.py jh43 translate other:Latin-en -i letter.docx
python main.py jh43 translate "other:Ancient Greek-en" -i passage.txt
python main.py jh43 transcribe other:Latin -i page.jpg
```

The name is sent to the AI as typed, and a language with no extension plugin gets the general instructions only. Only letters, spaces and `, . ' ( ) -` are accepted, up to 60 characters.

### Input

| Flag | Description |
|------|-------------|
| `-i <path>`, `--input <path>` | Input file. Can't be combined with `-c`. |
| `-c`, `--custom` | Type or paste the source text instead, finishing with `---` on its own line. Can't be combined with `-i`. |
| `-p <range>`, `--page_nums <range>` | Which pages to process — see [Page ranges](#page-ranges) |

**Input formats**

| Extension | Handling |
|-----------|----------|
| `.pdf` | Text extracted page by page; use `--scanned` for a scan with no text layer |
| `.docx` | Body text in document order; tables as tab-separated rows |
| `.txt` | Split into pages by character count (`default_page_size`) |
| `.md` | Markdown formatting preserved as-is |
| `.json` | Flattened to readable key/value lines, then split into pages |
| `.xlsx` / `.xls` | Each sheet as a header plus tab-separated rows, then split into pages (needs `openpyxl`) |
| Images | `.png` `.jpg` `.jpeg` `.gif` `.bmp` `.tiff` `.webp` — sent straight to a vision model |

### Output

| Flag | Description |
|------|-------------|
| `-o <path>`, `--output <path>` | Where to write the result. The extension decides the format. |
| `--auto-save` | Save automatically under a timestamped filename (produces `.txt`) |
| `--progressive-save` | Write each page as it finishes (`.txt` and `.md` only; can't be combined with `--preserve-media` or more than one worker) |

**Output formats**

| Extension | Output |
|-----------|--------|
| `.txt` | Plain text; Markdown tables drawn as ASCII box tables |
| `.md` | Markdown, written as-is; supports progressive save |
| `.pdf` | PDF with CJK font support; Markdown tables become real tables |
| `.docx` | Word document; Markdown tables become real tables |
| `.xlsx` | Excel workbook — Markdown tables become separate sheets ("Table 1", "Table 2", …), prose goes to a "Text" sheet; needs `openpyxl` |
| `.json` | If the response is valid JSON it's pretty-printed; otherwise wrapped as `{"content": "..."}` |

Anything else falls back to `.txt`.

### Document options

| Flag | Description |
|------|-------------|
| `-a`, `--abstract` | The document starts with an abstract; gives the model that context |
| `--toc` | The document has a table of contents: tidy the dot leaders (`............`) to five dots between title and page number |
| `--preserve-tables` | Ask the model to return tabular data as Markdown tables, which become real tables in PDF/Word or ASCII in plain text |
| `--scanned` | Treat a PDF as a scan: render each page as an image and read it with a vision model (PDF only) |
| `--spread` | The input is a two-page spread — two facing pages scanned together. Applies to images and `--scanned` PDFs. |
| `--preserve-media` | Carry embedded images from a `.docx` or `.pdf` source into the translated `.docx` (needs `-i` on a `.docx`/`.pdf` and `-o` on a `.docx`) |

### Formatting

| Flag | Description |
|------|-------------|
| `-f <name>`, `--font <name>` | Font name for PDF/Word output. The font file must be in `fonts/`. |
| `--font-size <pt>` | Body text size in points for PDF/Word output |

### Model and speed

| Flag | Description |
|------|-------------|
| `-w <int>`, `--workers <int>` | How many pages to work on at once (default 1). More than one turns off progressive save and uses untranslated source text as context. |
| `-m <model>` | Model to use — see [Specifying models](#specifying-models) |
| `-t <float>` | How varied the wording is, 0.0–2.0 |
| `-T <float>` | Another way of controlling variety, 0.0–1.0 |
| `-M <int>` or `-M max` | Longest response to accept per page |

### Notes and dry run

| Flag | Description |
|------|-------------|
| `-n`, `--notes` | Ask interactively where to add a note |
| `-ns <text>` | Add a note to the system prompt |
| `-nu <text>` | Add a note to the user prompt |
| `-nb <text>` | Add the same note to both |

The same three choices are in the browser: type the note in the job form's
**Notes for the model** box, and **Add that note to** says where it goes.
| `--dry-run` | Show the prompts without calling the API |

### Examples

```bash
python main.py jh43 translate jp-en -i paper.pdf -o output.pdf
python main.py jh43 translate zh-en -i article.docx -o translated.docx
python main.py jh43 translate en-jp -i notes.txt -o notes_jp.txt
python main.py jh43 translate jp-en -i paper.pdf -w 4           # four pages at once
python main.py jh43 translate jp-en -i paper.pdf -p "1-10"      # first ten pages
python main.py jh43 translate jp-en -i paper.pdf --scanned      # a scan, read by vision
python main.py jh43 translate jp-en -i spread.jpg --spread      # two facing pages
python main.py jh43 translate zh-en -i doc.docx -o out.docx --preserve-media
python main.py jh43 translate jp-en -i paper.pdf --preserve-tables
python main.py jh43 translate jp-en -i paper.pdf --dry-run
python main.py jh43 translate jp-en -c                          # paste the text
```

---

## `transcribe` — reading text off images

Read the text in an image, in a PDF of scanned pages, or in a folder of images. Provided by the `transcription` plugin; `transcription-ea` adds the flags marked below for East Asian languages.

```bash
python main.py jh43 transcribe <language> [options]
```

**Language:** a single code, e.g. `en`. Which codes exist depends on which plugins are installed.

| Flag | Description |
|------|-------------|
| `-i <path>`, `--input <path>` | An image file, a PDF of scans, or a folder of images processed in order |
| `-o <path>`, `--output <path>` | Where to write the result |
| `--spread` | The input is a two-page spread *(needs `transcription-ea`)* |
| `-P <int>`, `--passes <int>` | How many reading passes; more than one refines the result over several rounds *(needs `transcription-ea`)* |
| `--preserve-tables` | Ask the model to return tabular data as Markdown tables *(needs `transcription-ea`)* |
| `-m <model>` | Model to use — must be able to read images |
| `-t <float>` | How varied the wording is, 0.0–2.0 |
| `-T <float>` | Another way of controlling variety, 0.0–1.0 |
| `-M <int>` or `-M max` | Longest response to accept |
| `-n`, `--notes` | Ask interactively where to add a note |
| `-ns` / `-nu` / `-nb <text>` | Add a note to the system prompt, the user prompt, or both |
| `--dry-run` | Show the prompts without calling the API |

The same three choices are in the browser: type the note in the job form's
**Notes for the model** box, and **Add that note to** says where it goes.

```bash
python main.py jh43 transcribe en -i scan.png -o transcription.txt
python main.py jh43 transcribe en -i scans/        # a whole folder
python main.py jh43 transcribe en -i book.pdf     # every page of a scanned PDF
python main.py jh43 transcribe en -i scan.png --dry-run
```

---

## `transcription_review` — checking a transcription

Look over the output of an earlier transcription for mistakes, and return a report as JSON. Provided by the `transcription` plugin.

The input is the **text** a transcription produced — not the original image.

```bash
python main.py jh43 transcription_review <language> [-i <file> | -c] [options]
```

| Flag | Description |
|------|-------------|
| `-i <path>`, `--input <path>` | A saved transcription text file |
| `-c`, `--custom` | Paste the transcription instead, finishing with `---` |
| `-o <path>`, `--output <path>` | Where to save the report |
| `-m <model>` | Model to use |
| `-n`, `--notes` | Ask interactively where to add a note |
| `--dry-run` | Show the prompts without calling the API |

```bash
python main.py jh43 transcription_review en -i result.txt
python main.py jh43 transcription_review en -c
python main.py jh43 transcription_review en -i result.txt -o review.json
```

---

## Flags every command shares

Available on `prompt`, `translate`, `transcribe` and `transcription_review`:

| Flag | Description |
|------|-------------|
| `-o <path>`, `--output <path>` | Save the result to a file |
| `-m <model>`, `--model <model>` | Use a particular model |
| `-t <float>`, `--temperature <float>` | How varied the wording is, 0.0–2.0 |
| `-T <float>`, `--top-p <float>` | Another way of controlling variety, 0.0–1.0 |
| `-M <int>`, `--max-tokens <int>` | Longest response to accept; `max` for the longest the model can give |
| `--dry-run` | Show the prompts that would be sent, without calling the API |

If `-M` asks for more than the model can write in one answer, the sandbox asks
for the most it can write instead and says so, rather than sending a request
the provider would refuse. A model's limit is found when it is tested (see
[Adding models](configuration.md#adding-models)); for a model whose provider
never says, `-M` is sent as given. `-M max` asks for that limit outright, and
`max_tokens = "max"` in `preferences.toml` does it for every run — see
[Asking for the longest answer a model can give](configuration.md#asking-for-the-longest-answer-a-model-can-give).
In the web interface, the response-length box takes `max` too, and the **Max**
button beside it fills in that limit as a number.

---

## Page ranges

`-p` / `--page_nums` takes a comma-separated list of page numbers and ranges, counting from 1:

| Example | Pages processed |
|---------|-----------------|
| `"5"` | Page 5 |
| `"1-10"` | Pages 1 to 10 |
| `"4,15-17,20"` | Pages 4, 15, 16, 17 and 20 |
| `"4, 15-17, 20"` | The same — spaces are fine |

Leave it off to process everything.

---

## Specifying models

**Already in the catalog** — use the bare name:

```bash
python main.py jh43 prompt -m gpt-4o
python main.py jh43 prompt -m gpt-4o-mini
```

**Not in the catalog yet** — put `provider/` in front and the price is fetched from PortKey and saved:

```bash
python main.py jh43 prompt -m openai/gpt-4o-new
python main.py jh43 prompt -m google/gemini-2.5-pro
```

Only `openai` and `google` can be looked up this way. For any other provider, add the model to `model_catalog.json` in your settings location by hand — see [Configuration → Adding models](configuration.md#adding-models).

**An alternate endpoint** — put `name:` in front to route to a configured `[endpoints.<name>]`:

```bash
python main.py jh43 prompt -m my_cluster:llama-3-70b-instruct
python main.py jh43 translate jp-en -i paper.pdf -m my_cluster:llama-3-70b-instruct
```

The part before the colon names the endpoint; everything after is passed to it as the model name. Nothing is looked up or priced in the catalog, though the model is added to it so that it appears in lists from then on (see [Its models are added to the catalog for you](configuration.md#its-models-are-added-to-the-catalog-for-you)), and the endpoint's API key, if it has one, is read from `endpoints.<name>.key` in `settings.toml`. Token usage is still recorded.

A name with a colon of its own, as every Ollama model has, keeps it: `-m my_mac_studio:qwen3.8:27b-mlx` asks `my_mac_studio` for `qwen3.8:27b-mlx`. **A model name without an endpoint's name in front always runs on the built-in service**, even when one of your endpoints runs a model by the same name — see [If a model is available in more than one place](configuration.md#if-a-model-is-available-in-more-than-one-place).

See [Configuration → Alternate AI endpoints](configuration.md#alternate-ai-endpoints) for how to define one.

---

## Notes

`-n` / `--notes` asks where to put your note:

```
Add notes to (system / user / both / separate):
```

The inline flags set them directly, which is what you want in a script:

```bash
# A note on the system prompt
python main.py jh43 translate jp-en -i paper.pdf -ns "Preserve all footnote markers."

# The same note on both prompts
python main.py jh43 translate jp-en -i paper.pdf -nb "Academic journal style."

# Different notes on each
python main.py jh43 translate jp-en -i paper.pdf \
    -ns "Use formal register." \
    -nu "Preserve original paragraph breaks."
```

Notes are added as extra instructions alongside the default prompts. They never replace them.
