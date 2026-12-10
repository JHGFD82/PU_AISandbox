# Citations Plugin

Adds the `citations` command: turns the Zotero citations in a Word document into Chicago-style footnotes, writing a new copy and leaving the original alone. Ships with the main repository.

> **This file is a signpost, not a reference.** Nothing important is documented only here.

| Looking for | It's in |
|---|---|
| How to write a plugin of your own | [`docs/plugin-authoring-guide.md`](../../docs/plugin-authoring-guide.md) |
| How the web interface offers this beside an attached file | [`docs/plugin-authoring-guide.md`](../../docs/plugin-authoring-guide.md#3b-optionally-offer-your-action-beside-an-attached-file) |
| What this plugin's own code does | the module docstrings in [`plugin.py`](plugin.py) and [`src/footnotes.py`](src/footnotes.py) |

## What's particular to this one

Only citations inserted with Zotero's Word plug-in are recognised; a reference typed by hand is not. Only the citations and bibliography are sent to the model, never the rest of the text. Try `python main.py citations -i essay.docx --dry-run` to see what would be sent.

The standard is Chicago unless you choose another: `-s mla`, `-s oscola` or `-s sbl` on the command, the "Citation standard" list in the web form, or `style = "mla"` under `[citations_command]` in your `preferences.toml`. The button beside an attached file uses that last setting. Adding a standard means adding one entry to `STYLES` in `src/footnotes.py`.
