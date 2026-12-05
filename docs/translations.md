# Translating the web app

Workbench's web app (the chat, Stats, Studio, Settings, the tour and its notifications) can be shown
in another language. English is the source. Each other language is one file of translations, a
catalog, and a language with no catalog isn't offered. None ships: the code is ready, and a language
comes when someone who reads it sends one. Until then Settings has no Language row and
`wb server lang` says no translations are installed.

**Your language is welcome by pull request.** It is one JSON file and one check, below; a catalog
can start with a handful of strings and grow.

The languages a catalog can be written for: Arabic (`ar`, laid out right to left), German (`de`),
Greek (`el`), Spanish (`es`), French (`fr`), Hindi (`hi`), Italian (`it`), Japanese (`ja`), Korean
(`ko`), Portuguese (`pt`), Swahili (`sw`), Turkish (`tr`), Ukrainian (`uk`) and Simplified Chinese
(`zh-CN`). Another one also needs its code in `workbench/chat.py`'s `LANGS` (its name written in
itself) and `scripts/web.py`'s `PLURALS` (its plural forms), in the same pull request; a language
read right to left also goes in `chat.LANG_RTL` and `chat_static/src/i18n.ts`'s `I18N_RTL`.

## What a catalog is

`workbench/chat_static/i18n/<code>.json` is one JSON object. Each key is an English string exactly
as the page says it, and its value is the translation:

```json
{
  "Send": "Senden",
  "Not sent: {why}": "Nicht gesendet: {why}",
  "{count} task|{count} tasks": {"one": "{count} Aufgabe", "other": "{count} Aufgaben"}
}
```

- **The keys** are what `python3 scripts/web.py i18n strings` prints: every string the page says,
  read from the code as it is now, each with the files it comes from
  (`python3 scripts/web.py i18n strings > strings.json` to keep a copy while you work).
- **`{name}` placeholders** are filled in by the page: a person's name, a number, a file. Keep each
  one as it is, in whatever place your language puts it. A translation may not add, drop or rename one.
- **Backticks** mark a command the page draws as code, such as `` `wb server url` ``. Keep the
  backticks and the command inside them.
- **Plurals.** A key written `one form|other form` is said with a number. Its value is an object
  with your language's plural forms, as `Intl.PluralRules` names them, and `other` always:

  | Forms | Languages |
  |---|---|
  | `other` | ja, ko, zh-CN |
  | `one`, `other` | de, el, hi, sw, tr |
  | `one`, `many`, `other` | es, fr, it, pt |
  | `one`, `few`, `many`, `other` | uk |
  | `zero`, `one`, `two`, `few`, `many`, `other` | ar |

  A language with one form can give a plain string instead of the object.
- **Leave out** a string you haven't translated. The page shows its English, never a blank. A
  catalog can grow a string at a time.

Some keys come from the computer rather than the page: the Settings rows' labels and sentences
(`settings.py`, and Asking first's topics and levels from `studio.py`), the driver's status lines
(`story.py`) and some refusals (`chat.py`). The page
translates them when it shows them. A key with placeholders works as a pattern, so
`"{who} is listening in {where}."` translates every name and folder it is filled with.

Never translated: chat messages and replies, task specs and reports, file and model names, commands,
and anything else the orchestrator or an agent wrote. The app's installed name stays Workbench.

## Trying one on your own machine

A catalog beside your `chat.json` (`~/.config/workbench/i18n/<code>.json`) is read before the shipped
one, and its entries override the shipped ones key by key. So you can try a translation, or fix one
string, without touching the clone. An open page reloads when the file changes.

```sh
python3 scripts/web.py i18n check ~/.config/workbench/i18n   # your file against the strings
wb server lang de                                              # every device in German
wb server lang auto                                            # back to each browser's language
```

Settings › Web app › Language, there once a catalog is, does the same as `wb server lang`, and names
each language in itself.
`auto`, the default, picks each browser's first language that has a catalog, or else English.

## Sending it

A pull request adds one file, `workbench/chat_static/i18n/<code>.json` (and, for a language not
listed above, its code in `LANGS` and `PLURALS`). Before you send it, run

```sh
python3 scripts/web.py i18n check
```

CI runs the same check through `tests/test_i18n.py`. Strings you haven't translated, and keys the page
no longer uses, are counted, not failed. A wrong placeholder, a missing plural form or a file that
isn't JSON fails the check. Then open the pull request, or use `wb patch` (`wb patch send`, or
`wb patch zip` without GitHub). Once it is merged, the language is offered in Settings and by
`wb server lang`.

## For developers

- Every string a person reads or hears on the page goes through `t()`: text, `title`,
  `aria-label`, placeholders, toasts, confirmations and the document's title. A string with a
  number goes through `tn('one|other', n)`. Their first argument is one quoted literal, with any
  varying parts as `{name}` placeholders. `web.py i18n strings` can't list a template literal or a
  joined string: it names each on stderr and leaves it out, and the translator who needs it rewrites it. A name the code also compares in English (Settings' group
  titles) is listed with `i18nKey()` and said later through `t()`.
- `index.html`'s own words are found by element. An element whose content is only text and `<code>`
  is one string, with the code in backticks. Otherwise each of its text nodes is a string, and so are
  `aria-label`, `title`, `placeholder` and `alt`. Not translated: `data-story` (the story's sentences
  are translated where they are drawn), `translate="no"`, scripts and SVG. `app.ts`'s `i18nDom` and
  `web.py`'s `_Page` follow the same rule.
- Nothing else is a page change's step: the list of strings is made when a translator asks for it,
  never committed or checked, so a reworded string (the page's, a Settings row's, a refusal, the
  story's) needs no build and fails no check. A catalog's entry for the old wording is counted as one
  the page no longer says, never failed.
- A server string reaches the page filled (a name, a number) and is matched against the catalog's
  keys with `{name}`s that no page script says (`chat.server_keys`, sent with the catalog); the
  page's own templates are filled by the page, never matched. What a placeholder captured is kept
  as sent: a task, a file or a model is never translated.
- Right to left: the CSS uses logical properties (`margin-inline-start`, `inset-inline-end`,
  `text-align: start`), never `left` or `right` for a side that reads first or last.
- English is the page as it was. With no catalog, `t()` returns its source and nothing runs over
  the page.
