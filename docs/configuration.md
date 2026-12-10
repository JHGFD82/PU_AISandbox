# Configuration

An **installation** is three things, and they need not be in the same place.
Knowing which is which is what makes the rest of this page readable:

- **The package location** — the code itself. This is what you replace when
  you upgrade, and nothing of yours is kept in it.
- **The settings location** — your API keys, your settings and the model
  catalog. Setup asks where this should go and offers `PU_AISandbox_data` in
  your home folder. A marker file (`.installation`) inside the package records
  your answer, so the two find each other afterwards.
- **The data location** — the record of what each call cost, the months
  already closed, and the conversations. This is normally a `data/` folder
  inside the settings location, and it does not have to be: a person can have
  a folder of their own instead — one shared with them, or synced between the
  computers they work on. It is settled per person, in `settings.toml`. See
  [Somebody's folder somewhere else](#somebodys-folder-somewhere-else).

So "my files are in `~/PU_AISandbox_data`" is usually true of the settings and
often not true of the data. When first-run setup finds an existing
installation, it names the two separately for that reason.

| File | Where it lives | Purpose |
|------|----------------|---------|
| `settings.toml` | your settings location | API keys, endpoint credentials, web UI secrets, external usage-data sources — this installation's own private configuration |
| `model_catalog.json` | your settings location | Model pricing and capabilities |
| `preferences.toml` | your settings location | Your own adjustments to how the sandbox behaves |
| `data/` | your settings location, unless a person has a folder of their own | Usage history, archives, conversations, and a saved copy of who makes which model |
| `settings.default.toml` | the package, tracked by git | The defaults everyone starts from, plus alternate-endpoint definitions |
| A shared file | anywhere (optional) | Defaults a group wants to share, e.g. via Dropbox |
| `plugins/*/settings.toml` | the package, tracked by git | Each plugin's own defaults |

For a one-screen summary of every one of these — where it can live, whether a personal override exists, and how it's edited — see [Settings at a glance](#settings-at-a-glance) near the end.

---

## First-run checklist

```bash
# 1. Choose where your files live, and create them. This makes
#    settings.toml, model_catalog.json and preferences.toml in the
#    folder you pick. Nothing to copy by hand.
python main.py settings setup

# 2. Add whoever will be using it (prompts for netID, name and keys)
python main.py settings add-professor

# 3. Check it
python main.py --show-config    # who is configured — makes no API calls
python main.py --list-models    # the model catalog
```

Setup runs on its own the first time you use a copy that hasn't been set up, so you can also just run the command you actually wanted and answer its questions. `python3 start.py` covers the same two steps in a browser instead: a page asking where your files go, then the web interface's Settings page for adding people. Neither route is the lesser one — they write the same `settings.toml`.

If your files already exist — because you replaced the package with a newer copy — setup finds them, shows you what it found, and offers to carry them forward unchanged.

---

## `settings.toml` — this installation's private configuration

Everything specific to this one installation, and never to be synced or shared: API keys, the web UI's passphrase hash and session secret, alternate-endpoint credentials, and the list of external usage-data sources this installation reads.

Editing it programmatically (with the `settings` command below) is safe precisely because every edit happens locally, driven by a command typed at this machine's own keyboard — never over a network call, never as part of syncing files between machines. That reasoning does not extend to putting `settings.toml` in a synced folder (Dropbox, iCloud, OneDrive). Setup warns if the folder you choose looks synced, and re-checks at startup, because turning on Desktop & Documents syncing is one checkbox that retroactively uploads what is already there.

### Format

```toml
[professors.jh43]
name = "Jeff Heller"
key = "sk-...primary_key..."
backup_key = "sk-...backup_key..."   # optional

[professors.as12]
name = "Alice Smith"
key = "sk-...primary_key..."
```

- The table name (`jh43`, `as12`) is the person's **netID** — the university username they sign in with. It selects their API key, names their usage file, and is what you type on the command line.
- `name` — their display name. Shown in reports and in the web interface's person picker and nowhere else, so write it however reads best.
- `key` — primary PortKey API key, obtained through Princeton OIT.
- `backup_key` — used if the primary key fails. A warning is printed when it is.
- `usage_path`, `usage_mode` — optional; only where their work is kept somewhere other than this computer, such as a synced folder shared with them. See [Somebody's folder somewhere else](#somebodys-folder-somewhere-else).

### Why netIDs

A netID is letters and digits only, which means it can be used as a filename exactly as typed. That is the whole reason it is the identifier — there is nothing to make safe about `jh43`, so there is nothing for two parts of the code to disagree about.

Capitalisation doesn't matter when you type it. Anything that isn't a letter or a digit is rejected with an error, since the usual cause is a display name typed where a netID was wanted.

```bash
python main.py jh43 usage report
python main.py JH43 usage report            # same person
python main.py "Jeff Heller" usage report   # error: that's a display name
```

### Editing it from the command line

You change these by opening the file. There is no command for it: anyone
comfortable typing one can open `settings.toml`, and anyone who would rather not
has the web interface's **Settings** page, which reaches every value in it.

What the `settings` command still does is the handful of things an editor
cannot:

```bash
python main.py settings setup            # make the files in the first place
python main.py settings add-professor    # asks for netID, name and keys at a hidden prompt
python main.py settings list             # which optional values are set — never their values
python main.py settings export-shared    # build a settings file for a group to follow
python main.py webui set-passphrase      # asked twice, hidden, then hashed
python main.py webui set-session-secret  # generated, because nobody should invent one
```

API keys are only ever taken at a hidden prompt, never as a command-line flag,
so they cannot end up in your shell history or in a process listing. That is
the reason `add-professor` exists rather than being one more line to type into
the file — though you can put a key in `settings.toml` by hand if you prefer.

### Optional values

A plugin can declare its own optional dotted-path setting with `register_setting()` (`src/config.py`, the same mechanism a plugin uses to add a language), so it appears automatically in `--show-config` and `settings list`. Currently registered:

| Dotted path | Set by | Purpose |
|-------------|--------|---------|
| `webui.passphrase_hash` | `webui set-passphrase` | Unlock-gate passphrase for the web interface |
| `webui.session_secret` | `webui set-session-secret`, or by hand | Keeps browser sessions signed in across server restarts |
| `shared_settings.path` | By hand, or the web interface's Settings page | Path to a shared settings file — see [How settings layer](#how-settings-layer) |
| `endpoints.<name>.key` | By hand, or the web interface's Settings page | API key for an alternate endpoint — see [Alternate AI endpoints](#alternate-ai-endpoints) |

All are optional. Leaving them unset means no unlock gate, a fresh session secret each restart, no shared settings, and no alternate endpoints.

### Checking the configuration

```bash
python main.py --show-config
```

Prints everyone configured, their data-file paths and whether those files exist, and every optional setting registered above — including whether each is set, never the value itself.

---

## `model_catalog.json` — model pricing and capabilities

This lives in your settings location rather than in `settings.toml` for a practical reason: the sandbox writes to it on its own, registering pricing the first time you use `-m provider/model-name`. That kind of frequent automatic write is exactly what causes conflicts in a shared or synced file. Runtime settings change rarely enough to be safe to share; model pricing can change every time someone tries a new model.

### Schema

```json
{
  "config": {
    "pricing_unit": 1000000,
    "monthly_limit": 250.0,
    "provider_map": {
      "google": "vertex-ai",
      "mistral": "mistral-ai"
    }
  },
  "models": {
    "gpt-4o": {
      "input": 2.5,
      "output": 10.0,
      "supports_vision": true,
      "portkey_id": "openai/gpt-4o",
      "last_sync": "2026-05-11T13:33:46"
    }
  }
}
```

#### `config`

| Key | Type | Description |
|-----|------|-------------|
| `pricing_unit` | int | What the prices are per — `1000000` means prices are per 1M tokens |
| `monthly_limit` | float | Monthly spending limit in dollars, shown in usage reports. Advisory: see [Token Usage Guide](token-usage-guide.md#what-the-budget-does-and-doesnt-do) |
| `provider_map` | object | Maps a provider shorthand to the name PortKey uses |

### Which model does which job

Not set here. Each plugin declares the models its own work should use, and ships them in its own `settings.toml` — so `translate` names its models in `plugins/translation/settings.toml`, and the sandbox itself keeps no list of what any plugin wants. That is what lets a plugin be added without editing anything in `src/`.

To change one, edit your own `preferences.toml` — every plugin's model list is already listed there for you, commented out, with the plugin author's note about it. Uncomment the line and edit it. You never need to open anything inside `plugins/`. See [Plugin settings](#plugin-settings), and [`plugin-authoring-guide.md`](plugin-authoring-guide.md#which-models-your-plugin-uses) for what a plugin declares.

Each list is tried in order, and if none of the models in it are left the sandbox falls back to the cheapest one in the catalog that can do the job, saying so. That is a safety net, not a preference — it keeps things working but chooses on price alone.

### Adding models

**In the web interface** — open **Settings → Models**, type the model's name as
its provider and then the model separated by a slash (for example
`openai/gpt-5.2`), and choose whose API key to test it with. Nothing else is
needed: its price is looked up, and what it can do is worked out by trying it.

**From the command line** — use `provider/model-name` with `-m` on any command,
and the same thing happens:

```bash
python main.py jh43 prompt -m openai/gpt-4o-new
python main.py jh43 prompt -m google/gemini-2.5-pro
```

Either way, adding a model sends it a handful of one-token requests to settle
what no provider publishes anywhere readable:

| Question | Saved as |
|---|---|
| Can it read images and scanned pages? | `supports_vision` |
| What does it call the response-length setting? | `prefers.max_tokens_field` |
| What label does it want on an opening instruction? | `prefers.system_role` |
| Does it accept `temperature` and `top_p`? | `rejects` |
| What is the longest answer it can give, in tokens? | `max_output_tokens` |

The last is found by asking for ten million tokens: most providers refuse and
say what the most is. Some (Gemini and Mistral among them) accept the request
instead without saying, and the question is left unsettled for those models.

This matters because chat needs a model that can read images — a question typed
in the browser may carry a document — so a model whose capabilities were never
established is offered in the picker and then refused when you use it.

Anything that can't be settled is left alone rather than guessed at, and said
so. A model that couldn't be reached at all changes nothing.

**Testing a model again** — providers change, and a catalog entry may have
incomplete capability information. In the web interface, press **Test** beside
the model. From the command line:

```bash
python main.py settings test-model gpt-5.1        # one model
python main.py settings test-model                # the whole catalog
```

**A provider PortKey doesn't price** — add the entry by hand, then test it to
fill in the rest:

```json
"mistral-small": {
  "input": 0.1,
  "output": 0.3
}
```

### Which company a model is listed under

The web interface groups its lists of models by the company that made each one.
The sandbox finds that out from [OpenRouter](https://openrouter.ai)'s public
list of models, which is free and needs no account. It asks for the list at most
once a month and saves a copy as `data/model_makers.json` in your settings
location. Nothing you type is sent to OpenRouter; the sandbox only downloads its
list.

A model OpenRouter doesn't list by name is placed by the first word of its name,
so `qwen3.8:27b-mlx` running on your own computer is listed under Qwen, and
`gemma4:12b-mlx` under Google.

If a model ends up under the wrong company, or under **Other**, add `owner` to
its entry in `model_catalog.json`. That is used as written, and always wins:

```json
"my-model": {
  "input": 0.1,
  "output": 0.3,
  "owner": "Mistral"
}
```

If the list can't be reached, for example because the computer is offline, the
sandbox goes on using the copy it saved last. Without any saved copy, a model is
listed under the provider in its `portkey_id`, or under **Other**.

### Viewing it

```bash
python main.py --list-models
```

---

## `settings.default.toml` — runtime defaults

Tracked by git and shipped with the package. It holds the defaults for everyone; to change any of them for yourself, copy the lines you want into `preferences.toml` in your settings location.

Editing it in place has a second cost beyond being overwritten: this file and every `plugins/*/settings.toml` are tracked by git, so an edited copy of one stops the sandbox being able to update itself, and says so rather than undoing your change. `preferences.toml` sits outside the package and is never touched by an upgrade, which is why it is the place for anything you set yourself.

```toml
[prompt]
temperature = 0.7
top_p = 1.0
max_tokens = 4000
default_system_prompt = "You are a helpful assistant."

[retry]
page_delay_seconds = 3.0
max_retries = 10
retry_delay_seconds = 5.0
request_timeout_seconds = 300.0

[processing]
default_parallel_workers = 1
default_ocr_passes = 1
default_page_size = 2000
max_parallel_workers = 50

[output]
default_font_size = 9

[budget]
warning_threshold_pct = 80
```

### `[prompt]`

| Key | Default | Effect |
|-----|---------|--------|
| `temperature` | `0.7` | How varied the wording is, for the `prompt` command |
| `top_p` | `1.0` | Another way of controlling variety, for the `prompt` command |
| `max_tokens` | `4000` | Longest response the `prompt` command will accept — a number, or `"max"` (see below) |
| `default_system_prompt` | `"You are a helpful assistant."` | Used when `-s` isn't passed |

### Asking for the longest answer a model can give

Every model has its own limit on how long an answer it can write — 16,384
tokens for one, 128,000 for another — so one number in `max_tokens` is too
short for some models and more than others allow. To ask each model for as
much as it can give, write `"max"` instead of a number, in any section that
has a `max_tokens` setting:

```toml
# preferences.toml
[prompt]
max_tokens = "max"

[translation]
max_tokens = "max"
```

The quotation marks are needed. On the command line, `-M max` does the same
for a single run; in the web interface, type `max` into the **Max response
tokens** box of a conversation's options or of a job's form.

A model's limit is learned when it is tested (see [Adding models](#adding-models)),
and not every provider says what it is. For a model whose limit isn't known,
`"max"` asks for the number that section would otherwise use — 4,000 for
`[translation]`, 8,000 for `[image_translation]`, and so on — and a warning
names the model. Running `python main.py settings test-model <model>` may find
the limit out.

A longer allowance doesn't cost anything by itself: you pay for the words the
model actually writes, not for the room it was given.

### `[retry]`

| Key | Default | Effect |
|-----|---------|--------|
| `page_delay_seconds` | `3.0` | Pause between pages when processing one at a time |
| `max_retries` | `10` | How many times to retry after a temporary failure or a content-filter refusal |
| `retry_delay_seconds` | `5.0` | How long to wait between those attempts — the same every time |
| `request_timeout_seconds` | `300.0` | How long to wait on a provider that has gone quiet before giving up. Raise it if long pages are being cut off mid-translation; lower it if you would rather hear about an outage sooner |

### `[processing]`

| Key | Default | Effect |
|-----|---------|--------|
| `default_parallel_workers` | `1` | Default `-w` value; `1` means one page at a time |
| `default_ocr_passes` | `1` | Default `-P` value; more than one enables multi-pass OCR refinement |
| `default_page_size` | `2000` | Characters per page when splitting a `.docx` or `.txt` into pages |
| `max_parallel_workers` | `50` | Hard cap on how many pages can be in flight at once |

### `[output]`

| Key | Default | Effect |
|-----|---------|--------|
| `default_font_size` | `9` | Body text size, in points, for PDF and Word output |

### `[budget]`

| Key | Default | Effect |
|-----|---------|--------|
| `warning_threshold_pct` | `80` | Share of `monthly_limit` at which `usage report` and the web sidebar start warning |

Command-line flags (`-t`, `-T`, `-M`, `-w` and the rest) override all of these, for that one run.

---

## How settings layer

Settings merge from up to three layers. Each is optional, and each overrides only the keys it actually mentions — a layer that doesn't name a section, or a key inside one, leaves the layer below untouched.

1. **`settings.default.toml`** in the package — the defaults, the same for everyone.
2. **A shared file**, if `shared_settings.path` is set in `settings.toml`. Any path, in the same format as `settings.default.toml` — for example one synced across a research group with Dropbox. This lets a group share a cluster's worker count, a group-wide font size, even a shared endpoint definition, without anyone hand-editing their own copy. Nothing changes unless the pointer is set.
3. **`preferences.toml`** in your settings location — your own adjustments, and the last word. Even with a shared file in play, a setting placed here wins, so one person can override just their own quirk without touching the file everyone else reads. Setup creates it already commented with examples, and because it sits outside the package it survives upgrading.

```toml
# preferences.toml
[processing]
default_parallel_workers = 4
```

`settings.toml` itself is never layered — it is this installation's own private configuration, not a set of defaults.

### Adjusting your preferences in the browser

You don't have to open `preferences.toml` in a text editor. The web interface's **Settings** page has a **Preferences** tab that lists every setting the sandbox and its plugins allow you to adjust, grouped as in the files, each with the plugin author's explanation of it.

1. Open **Settings** and choose **Preferences**.
2. Open a group, such as `translation`, and find the setting.
3. Beside it you will see what it is set to now, and where that comes from: **default** (what the sandbox or plugin ships), **set by your group** (your shared settings file decides it), or **your preference**.
4. Type a new value and choose **Save**. It is written into your `preferences.toml` under the right heading, and everything else in the file — your other settings, the explanations, comments you wrote — is left as it was.
5. To undo it, choose **Use the default** (or **Use the group's value** where your group has decided it). Your line is taken out and the value underneath applies again.

A setting your group has decided is marked as theirs and shows their value, but you still have the last word, as everywhere else: a value you save here applies to you alone and overrides the group's. The page says so beside it, so nobody does it by accident.

A value the sandbox couldn't use is refused with an explanation, and nothing is written. A response length (`max_tokens`) takes a whole number or the word `max`; a list of models can't be empty; a number setting needs a number. If your `preferences.toml` already has a mistake in it that stops it being read, the page says so, and won't add to it until it is put right.

**Changes apply the next time the sandbox is restarted**, because settings are read once at startup. Use **Quit** on the Settings page and start it again. The two choices under **Conversation Attachment Storage** are read each time they are needed, and apply straight away.

A plugin needs to do nothing to appear here: its `settings.toml` is what is listed.

### Setting up a shared file for a group

If several people should follow the same settings — a lab agreeing on which models to use, or one worker count for a shared cluster — one person looks after a file everyone points at. Nothing creates or edits that file automatically, including the sandbox: it lives somewhere that syncs, and several installations writing to it is how you get conflicted copies. So it is made deliberately.

Whoever looks after it does this:

**1. Make a draft.** Either way works — nobody has to use the terminal for this.

*In the web interface:* open **Settings → Shared settings**. Two ways from there:

- **Choose settings for the group…** opens a list of every setting with what each one does. Tick what the group should share, adjust the values, and download the result. Anything your group already decided is ticked for you, and anything that has appeared since is marked **NEW** — with a filter to show only those.
- **Download the whole file instead** hands you the same file with everything commented out, to edit in a text editor.

*At the command line:*

```bash
python main.py settings export-shared
```

This writes **`shared-settings.toml`** into their settings location (`~/PU_AISandbox_data/shared-settings.toml` unless they chose somewhere else). The command prints the full path, and `--output` puts it somewhere else instead.

Either way it lists **every** setting the sandbox and the installed plugins have, with each author's explanation, all commented out — so a draft placed unedited changes nothing for anyone.

**2. Edit it, and rename it if you like.**

If you used **Choose settings for the group…**, this is already done — the downloaded file contains exactly what you ticked. Otherwise, uncomment the settings the group should share and adjust them; the file is plain text with an explanation above every setting.

Either way the name is yours to choose.

The name is yours to choose. `shared-settings.toml` is just what the draft comes out as; `nurikabe-lab.toml` or `chinese-history-group.toml` may mean more to the people using it. Each installation stores the full **path** you give it, not a name, so renaming costs nothing — do it now, before anyone points at the file, and you won't have to update them later.

**3. Put it where the group can reach it.**

A synced folder, a network share, anywhere every member can read.

**4. Tell each member to point at it, once.** Again, either way.

*In the web interface:* **Settings → Shared settings → Shared settings file path**, paste the path, Save.

*At the command line:*

```bash
Add this to `settings.toml`:

```toml
[shared_settings]
path = "/path/to/whatever-you-called-it.toml"
```
```

That is the only step each member does, and they only do it once.

**Keeping it current.** Settings appear as plugins are updated. A member who needs one that the shared file doesn't mention will see the plugin's own value in their `preferences.toml` rather than a `# currently set by your group's shared settings` label — that's their cue to ask. Whoever looks after the file then makes a fresh draft — **Choose settings for the group…** again, where anything added since their file was written is marked **NEW** and can be filtered down to on its own, or:

```bash
python main.py settings export-shared --from /path/to/shared-settings.toml
```

The download button needs no argument: it carries across from whatever this installation's shared-settings path points at. Decisions already in the file are carried across exactly as written, trailing comments and all. Anything that has appeared since is marked `# NEW:` and left commented, so a second draft shows what is worth a look rather than needing to be read from scratch. They edit, and replace the file in the shared location.

A plugin's own settings layer the same way (see [Plugin settings](#plugin-settings)): the plugin's `settings.toml` first, then the shared file, then `preferences.toml`. So `[translation] temperature = 0.2` in your `preferences.toml` overrides what the translation plugin ships, without editing anything inside `plugins/`.

---

## Where a conversation's files are kept

Each conversation in the web interface has a folder of its own, under your settings location:

```
data/conversations/<netid>/c_8f2a1c9de4b7a501/
    conversation.json     what was said, and by which model
    settings.txt          a readable note of the model, sampling settings and instructions
    attachments/          pictures attached to chat messages, and the documents you
                          supplied (those only if you turn that on, below)
    outputs/              files a translation or transcription job produced
```

Somebody with a shared folder set to record work into keeps their conversations there instead, beside the record of what that work cost — see [Somebody's folder somewhere else](#somebodys-folder-somewhere-else).

The point is that a whole piece of work sits in one place you can open, keep, back up, or cite. Each conversation's **⋮** menu has **Open this conversation's folder**, which opens it in Finder or Explorer. (That only appears when the browser is on the same computer as the sandbox — a folder can only be opened on the machine it is on.)

A conversation saved as a loose file is moved into its own folder automatically the first time the web interface reads it. Nothing is copied and nothing is left behind.

### Keeping the documents you supply

By default the sandbox reads the text out of a document you give it, keeps that text in the conversation, and does not keep the document itself — otherwise every translated file would be stored twice, once where you put it and once here, growing forever.

If you would rather have the originals filed with the conversation — worth it for work you may need to show or cite — turn this on in `preferences.toml`:

```toml
[webui]
keep_supplied_documents = true
```

Two documents with the same name do not overwrite each other; the second becomes `report (2).pdf`.

Pictures attached to a chat message are kept whatever this says. There is no text to read out of a picture, so the picture itself is what the model is shown — and it is shown again with every later message in the conversation, so it has to be there to show. A scanned TIFF or BMP is kept as a PNG, and a very large picture is kept at the smaller size it was sent at.

---

## When a model turns part of a request down

Providers differ over which optional parts of a request they allow, and there is no way to know in advance. When one is refused, the sandbox notes which part and leaves it out from then on, so the same failure does not happen twice. You may see a warning the first time it happens; after that it is silent.

Nothing is ever forgotten on its own — that would bring the original failure back on a schedule. To see what has been learned:

```bash
python main.py settings model-quirks
```

```
mistral-small-2503
  stream_options  (noted 2026-07-29)
    Error code: 422 - azure-ai error: Extra inputs are not permitted…
```

If a provider has since started accepting something, have it worked out again:

```bash
python main.py settings model-quirks mistral-small-2503
```

The next request includes it once more. If the provider still turns it down, that is noted afresh and nothing is lost — so the worst this costs is one failed request. Anything written into `model_catalog.json` by hand is left alone; only what the sandbox learned for itself is forgotten.

---

## Alternate AI endpoints

An `[endpoints.<name>]` table describes an AI endpoint other than the built-in service — a model running on an HPC cluster or other self-hosted inference server, or a provider's direct API (many expose an OpenAI-compatible interface reachable with just a URL, and a key if they ask for one).

Definitions merge through the same three layers as every other setting, and so does the credential, in `settings.toml`, because credentials are never meant to be shared or layered.

An endpoint must speak the OpenAI API's language, which nearly every self-hosted server and provider does; that is assumed unless you set `openai_compatible = false`, which makes the sandbox refuse it plainly instead of failing in a way that looks like the endpoint's fault. Setting `verify_ssl = false` turns off the check on the endpoint's certificate — sometimes the only way to reach a cluster with an internal one — and the sandbox writes a warning to the log each time it connects that way.

Calls to one of these are counted but carry no cost, and are reported on their own — the sandbox's prices are Princeton's and do not describe anyone else's service. See [Alternate endpoints are counted, but not costed](token-usage-guide.md#alternate-endpoints-are-counted-but-not-costed).

### Defining one

```toml
# preferences.toml, or the shared settings file your group follows
[endpoints.my_cluster]
name = "My HPC Cluster"
base_url = "http://my-cluster.internal:8000/v1"
openai_compatible = true
default_model = "llama-3-70b-instruct"
timeout = 30
verify_ssl = false
```

| Field | Required | Default | Description |
|-------|----------|---------|-------------|
| `name` | No | table name | Label shown in logs |
| `base_url` | **Yes** | — | Root URL of the API |
| `openai_compatible` | No | `false` | When `true`, uses the OpenAI SDK pointed at `base_url` |
| `default_model` | No | none | Model used when the colon syntax names none |
| `timeout` | No | `30` | How many seconds to wait for a reply before giving up. Raise it for a model running on your own hardware — see below |
| `verify_ssl` | No | `true` | Set `false` for an internal cluster with a self-signed certificate |

`timeout` is the setting most worth changing. Thirty seconds is comfortable for
a server that answers quickly, and far too short for a large model running on
your own machine: reading one scanned page can take a couple of minutes there,
where the built-in sandbox is allowed 300 seconds for the same work. If pages
fail with *Request timed out* while the model is plainly still working, that is
this setting — put `timeout = 600` in the endpoint's table and try again.

`base_url` is the address the sandbox adds `/chat/completions` to, so it usually ends in `/v1`. **For Ollama it is `http://localhost:11434/v1`**, not the `/api/generate` address most of Ollama's own documentation shows: that is Ollama's own way of being reached, and the sandbox can only talk the way OpenAI's servers do. If an endpoint's address is one of these recognisable mistakes, the sandbox refuses it before sending anything, says so on the Settings page, and tells you what to change it to.

`default_model` has to be written exactly as the endpoint lists it, tag included — for Ollama, `gemma4:12b-mlx` rather than `gemma4`. If the endpoint does not run a model by that name, the sandbox leaves it out of the list of models and warns you with the names the endpoint does run.

**Not in `settings.default.toml`.** That file is inside the package: it is
tracked by git, replaced whenever the sandbox is updated, and committable by
accident. An endpoint put there is lost on the next update, or published. Use
`preferences.toml` in your settings location, or the shared settings file your
group follows.

### Its API key, if it has one

A model running on a cluster or on your own computer usually asks for no key at all, and if that is your situation there is nothing to add here: leave the key out and the endpoint works as it is. You only need a key when the endpoint turns requests away without one, which a provider's own API always will, and in that case the request fails with an authentication error.

**Put it in `settings.toml`.** That file belongs to this installation alone: it
is never shared, never layered, and never syncs anywhere. It is where the
professors' own API keys already live.

```toml
# settings.toml, in your settings location
[endpoints.my_cluster]
key = "sk-..."
```

The key may instead go beside the rest of the endpoint's settings, in
`preferences.toml` or in the shared settings file:

```toml
# preferences.toml, or the shared settings file — see the warning below
[endpoints.my_cluster]
name = "My HPC Cluster"
base_url = "http://my-cluster.internal:8000/v1"
openai_compatible = true
key = "sk-..."
```

That works, and there are good reasons to want it — a departmental cluster with
one credential everybody uses is the obvious one. But it is a risk you are
taking on deliberately: a key in a shared file is a key given to everyone who
can read that file, and a shared file usually lives somewhere that syncs.

`settings.toml` wins when both are set, so a personal key overrides a group's
without anyone having to arrange it.

Either way the key is stored as text anyone with the file can read. None of
these files is tracked by git.

### If a model is available in more than one place

A model name on its own, such as `-m gpt-oss-120b`, always runs on the built-in Princeton AI Sandbox. To run a model on one of your endpoints you always have to say so, by putting the endpoint's name and a colon in front of it: `-m my_cluster:gpt-oss-120b`. This ensures your work never goes somewhere you did not choose, which matters because the two are not the same: the Sandbox is billed to your budget, and your cluster is not.

When the model you name is also available on one of your endpoints, the sandbox still runs it on the Sandbox, and tells you where else it could have gone:

```
'gpt-oss-120b' is available in more than one place: on the Princeton AI Sandbox, and on
'my_cluster'. It will run on the Princeton AI Sandbox, since a model name on its own always
does. To run it on my_cluster instead, put that name in front of it:
    -m my_cluster:gpt-oss-120b
```

Ollama puts a colon in every model's name (`qwen3:8b`, `qwen3.8:27b-mlx`), so those always need the endpoint in front as well: `-m my_mac_studio:qwen3.8:27b-mlx`. If you leave it off, the sandbox reads `qwen3.8` as the name of an endpoint, and stops to tell you which of your endpoints actually runs that model.

The web interface does not have this problem, because its list of models shows each endpoint's models under their full names.

### Its models are added to the catalog for you

You do not need to add an endpoint's models to `model_catalog.json` yourself. The sandbox asks each endpoint which models it runs whenever you open the web interface's list of models or run `python main.py --list-models`, and writes each one into the catalog under the same name `-m` takes, such as `my_cluster:llama-3-70b`. This means a model you have just loaded on your cluster appears in the web interface's menu on its own, and choosing it there sends the work to your cluster. Nearly every OpenAI-compatible server (vLLM, Ollama, LM Studio and the like) answers this question; for one that does not, the endpoint's `default_model` is added regardless, and so is any model you name with `-m my_cluster:model-name`.

```json
"my_cluster:llama-3-70b": {
  "endpoint": "my_cluster",
  "model": "llama-3-70b",
  "added": "2026-09-16T14:11:43"
}
```

These entries carry no price, because calls to an endpoint are counted but never costed, and for the same reason one is never chosen as the cheapest model for work meant for the built-in service. The web interface asks each endpoint at most once an hour, so opening the menu repeatedly does not keep asking your cluster.

A model the endpoint stops listing is taken out of the catalog the next time it is asked, and so is every model of an endpoint you remove from your settings, since choosing either would only fail. **An endpoint that is switched off or does not answer keeps every model it had**: a cluster that is down for the afternoon has not stopped running them.

A newly added model is treated as unable to read images until you find out otherwise. To test it, run `python main.py settings test-model my_cluster:llama-3-70b`, or press the test button beside it on the web interface's Settings page; the test is sent to your endpoint, not to the built-in service. You can also set `"supports_vision": true` on its entry by hand, and that stays for as long as the model does.

## Somebody's folder somewhere else

One person's work is normally kept in this installation's settings location.
It doesn't have to be. Two situations put it elsewhere:

- **You want to see someone else's spending.** A professor runs their own copy,
  pointed at a folder that syncs — Dropbox, OneDrive, a shared drive. Whoever
  looks after several people's accounts names that folder on their own
  installation, and one report then covers everybody without anyone copying
  files around.
- **One person works on several computers.** All of them use the same synced
  folder, and each keeps the same running total and the same conversations.
  There is no limit on how many: every API call writes its own small file,
  named after the computer that wrote it and never edited again, and every
  conversation is a folder of its own — so no two computers can ever make
  conflicting edits to one file. Five machines and one folder is the ordinary
  case.

The folder belongs to the person whose work it holds, so it is recorded on
them. Set it on the web interface's **Settings** page — open **Shared folder**
beside their name — or add two lines to their table in `settings.toml`:

```toml
[professors.jh43]
name = "Jeff Heller"
key = "..."
usage_path = "/Users/heller/Dropbox/Sandbox-Shared/data"
usage_mode = "shared-write"
```

`usage_mode` is one of two things:

- **`read-only`** (what you get if you leave it out) — adds what is already in
  that folder to their spending, and never changes it. This is what following
  somebody else's spending wants. Their conversations stay here, because
  writing them into that folder would be writing.
- **`shared-write`** — this is their folder, and their work goes in it: what
  each call cost, and their conversations. This is what several computers
  keeping one running total want. Use it only where work is genuinely done
  under that person's key.

### Changing it moves what is already there

Setting a folder, clearing one, or turning it from read-only to also-write
moves that person's work to wherever it now belongs — the calls of the month
under way, every finished month, and their conversations with everything
attached to them. Nothing is left in the old place and nothing has to be moved
by hand.

You are told what moved. Where the same month exists at both ends — which is
what happens when somebody is switched partway through one — the two are added
together rather than one replacing the other.

Nothing is deleted until the copy has been made, so a move that fails leaves
everything where it was. Two things are deliberately not moved, and are named
in what you are told rather than being dealt with quietly:

- A conversation already in the new folder under the same name. It is left
  alone; nothing is written over.
- A month recording totals without the individual calls behind them. Those
  totals cannot be added to another month's without inventing records, so the
  file stays and is yours to move.

Turning a folder to **read-only** brings their work back here, because a folder
only being watched is never written to.

### When a folder isn't there

An external drive that isn't plugged in, a synced folder that hasn't come down
yet, a path typed wrong. A folder named in the settings and missing from the
disk contributes no figures — and no figures is also what somebody who hasn't
spent anything contributes, so reports say which folder is missing rather than
showing a total that quietly leaves it out. The spending panel says so above
the figures, `usage report` says so before printing any, and the HTML report
warns at the top.

Only absence is caught this way. A folder that is present but that a sync
service hasn't filled in yet can't be told apart from a folder with no work in
it, and nothing pretends otherwise.

### Several computers in the same conversation

Each conversation has a folder of its own, so two computers working on
different conversations keep their work separately. When the same conversation
is edited on two computers, the messages are combined:

- **Both online.** What is on disk is read again immediately before writing, so
  a message that arrived in between is kept.
- **One offline.** The sync service notices when it reconnects, keeps one
  version and renames the other — Dropbox calls it a *conflicted copy*, and
  OneDrive, Google Drive and Syncthing each have their own wording. Opening the
  conversation reads whatever was set aside, puts those messages back in the
  order they were said, and removes the copy once they are safely in.

Nothing in the sandbox ever deletes a message, only adds, which is what makes
combining two versions always the right answer. A copy that cannot be read is
left exactly where it is rather than removed, so there is still something to
recover by hand.

### What is in it

A shared folder holds one person, so nothing inside it is filed under a netID —
the folder already says whose it is:

```
their-folder/
    calls/2026-08/            one file per API call this month: what it cost
        20260806T174536_ce762d_toms-mac.json
    archives/2026-07.json     a month that has ended, folded into one file
    conversations/c_8f2a1c9de4b7a501/
        conversation.json     exactly as described above
        attachments/
        outputs/
```

Each call's file is named after the moment it happened, a few random
characters, and the computer that wrote it — so two computers writing at the
same instant still write two files. Nothing rewrites a file that already
exists, which is what makes a sync service safe here.

One folder each, and it is per person on purpose — one professor may be happy
for work to be done from a shared folder while another wants only their
spending followed. To see what is configured:

```bash
python main.py jh43 usage sources list
```

That lists every folder, for everybody. A netID is asked for because every
`usage` subcommand asks for one, but this subcommand doesn't use it.

Every file written into a shared folder is named after the installation that
wrote it. That name is worked out from the computer; to set it yourself, put it
in `settings.toml`:

```toml
[usage_sources]
source_id = "toms-mac"
```

---

## Plugin settings

Each bundled plugin ships its own `settings.toml` in its plugin directory, tracked alongside the plugin. The plugin's `src/settings.py` finds it by walking up from its own file to the nearest `settings.toml` containing one of its sections. Plugin settings never collide with the root `settings.default.toml` — they have no section names in common.

**You don't have to go looking in `plugins/` to change any of this.** On every run the sandbox reads each installed plugin's settings file and adds anything not already there to your own `preferences.toml`, commented out, carrying the plugin author's explanation with it. Uncomment a line to take that setting over — or use the web interface's Preferences tab, which does it for you ([above](#adjusting-your-preferences-in-the-browser)).

They arrive commented rather than live on purpose. A live copy would pin the setting the moment it appeared, so a plugin shipping a corrected value later — a retired model swapped out — would be silently overruled by the frozen copy. Commented, the plugin's value keeps applying until you deliberately take it over.

Nothing you have already written is touched, so a value you have set, or a comment you have added, stays exactly as it is.

**A shared settings file is never written to.** It belongs to a group, is looked after by one person, and usually lives somewhere that syncs — several installations appending to it is how you end up with duplicated blocks or conflicted copies. Whoever looks after it produces it deliberately and tells the group to point at it.

Where a shared file already sets something, your `preferences.toml` shows *that* value rather than the plugin's, labelled `# currently set by your group's shared settings`. So uncommenting a line can never quietly undo a decision your group has made — and if a setting you need isn't in the shared file at all, you'll see the plugin's value instead, which is your cue to ask whoever looks after it to add it.

See [`plugin-authoring-guide.md`](plugin-authoring-guide.md#plugin-settings) for how to add settings to a new plugin.

### `translation` — `plugins/translation/settings.toml`

Also used by `translation-ea`, which ships an identical file.

**`[translation]`**

| Key | Default | Effect |
|-----|---------|--------|
| `temperature` | `0.5` | How varied the wording is |
| `top_p` | `0.5` | Another way of controlling variety |
| `max_tokens` | `4000` | Longest response per page |
| `context_percentage` | `0.65` | How much of the previous page is carried forward as context (0.0–1.0) |

**`[image_translation]`** — used with `--scanned` or an image input.

| Key | Default | Effect |
|-----|---------|--------|
| `temperature` | `0.3` | Slightly varied, to read ambiguous characters from context |
| `max_tokens` | `8000` | Higher, because the output holds both a transcript and a translation |

### `transcription` — `plugins/transcription/settings.toml`

Also used by `transcription-ea`.

**`[ocr]`**

| Key | Default | Effect |
|-----|---------|--------|
| `temperature` | `0.0` | Completely predictable — the best defence against invented text |
| `top_p` | `0.1` | Very low, to stop the model inventing characters |
| `max_tokens` | `4000` | Longest response per image |
| `frequency_penalty` | `0.5` | Discourages repeating the same words |
| `presence_penalty` | `0.3` | Encourages variety |

**`[transcription_review]`**

| Key | Default | Effect |
|-----|---------|--------|
| `temperature` | `0.1` | Low, for precise error detection |
| `top_p` | `0.5` | Focused |
| `max_tokens` | `4000` | Longest report; raise it for very long transcriptions |

### `webui` — `plugins/webui/settings.toml`

| Key | Effect |
|-----|--------|
| `session_cookie_name` | Name of the browser cookie that keeps you signed in |
| `compaction_threshold` | How full a model's context window has to get before a conversation is summarised on the next turn |

---

## Optional dependencies

Some formats need a package that isn't in the core `requirements.txt`. Their absence degrades gracefully.

| Package | Needed for | Without it |
|---------|-----------|------------|
| `openpyxl` | `.xlsx` output, and `.xlsx`/`.xls` input | Output falls back to `.txt`; input raises an error |

```bash
pip install openpyxl
```

---

## Settings at a glance

| Setting | Where it's stored | Can it live somewhere shared? | Personal override? | Command line | Web interface |
|---|---|---|---|---|---|
| Names and API keys | `settings.toml`, your settings location | No — never sync `settings.toml` | N/A | ✅ `settings add-professor` / `remove-professor` | ✅ `/settings` — add, remove, replace primary or backup key |
| Web UI passphrase | `settings.toml` (`webui.passphrase_hash`) | No | N/A | ✅ `webui set-passphrase` | ✅ `/settings` — hashed server-side, never shown |
| Web UI session secret | `settings.toml` (`webui.session_secret`) | No | N/A | ✅ by hand or in the browser / `--generate` | ✅ `/settings` |
| Shared-settings pointer | `settings.toml` (`shared_settings.path`) | No — it's just a path | N/A | ✅ by hand or in the browser / `unset` | ✅ `/settings` |
| A shared-settings draft to edit and place | Nowhere — handed to you, never saved | ✅ that's the point; you place it | N/A | ✅ `settings export-shared` | ✅ `/settings` → Choose settings for the group, or download the whole file |
| Endpoint API keys | beside the definition, or `settings.toml` | ✅ if the group shares one credential | ✅ `settings.toml` wins | ❌ hand-edit TOML | ❌ |
| Endpoint definitions | `preferences.toml`, or a shared file — never the package | ✅ a group can share one | ✅ `preferences.toml` wins | ❌ hand-edit TOML | ❌ |
| Model pricing | `model_catalog.json`, your settings location | Not designed for it — kept separate precisely to avoid concurrent-write conflicts | N/A | Indirectly: `-m provider/model` registers pricing | ❌ |
| Runtime defaults | `settings.default.toml`, in the package | N/A — this is the shared baseline | ✅ `preferences.toml` | ❌ hand-edit TOML | ✅ `/settings` → Preferences |
| Shared runtime defaults | Wherever `shared_settings.path` points | ✅ that's the point | ✅ `preferences.toml` still wins | Pointer only, by hand | Pointer only, via `/settings` |
| Plugin defaults | Each plugin's own directory, tracked by git | N/A | ✅ `preferences.toml`, offered commented out | ❌ hand-edit TOML | ✅ `/settings` → Preferences |
| Where a person's work is kept | `settings.toml` (`usage_path` on the person) | ✅ that's the point — it points at another installation's `data/` folder | N/A | ✅ `usage sources list`; add and remove by hand | ✅ `/settings` |

Every "✅ `/settings`" row is served by the web interface's `/settings` route (`plugins/webui/src/templates/settings.html` and the `/api/settings/*` routes in `plugins/webui/src/app.py`), behind the same unlock passphrase as the rest of it. A first-time visitor with nobody configured is sent straight there rather than to an empty chat screen, and the section order flips depending on whether anyone is configured yet — people first on an empty installation, shared settings first once there's at least one person, since that's the more likely thing to come back and adjust.
