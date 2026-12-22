# Contributing

Issues and pull requests are welcome, in Spanish or English.

## Ground rules

- **Standard library only.** The agent runs on a stock VPS Python (3.9 on AlmaLinux 9) with no virtualenv. Don't add dependencies.
- **Python 3.9 compatible.** CI runs the suite on 3.9, 3.12 and 3.14. Watch for 3.10+ APIs (`match`, `X | Y` outside annotations, `zip(strict=...)`).
- **Human in the loop.** Nothing reaches LinkedIn without a Telegram button tied to the exact text and image. Keep it that way.
- **Never repeat a request that publishes.** Anything that creates a post goes through `LinkedIn.create_post()` and `vla/publisher.py`, which tell "it wasn't published" from "nobody knows".
- **Treat pages, feeds and model output as untrusted.** Fetch outside URLs with `http.fetch_public`, escape for Telegram with `esc()`, and validate what Claude returns.
- **Code, comments and messages are in Spanish**; README.md, the changelog and the security notes, in English. Both READMEs say the same.

## Local development

```bash
python -m unittest discover -s tests -t .
shellcheck deploy/install.sh
```

The tests use fakes for Telegram, Claude, Chromium, LinkedIn and the sources, so they need no network and no tokens. To render the images and the carousel for real, point `VLA_TEST_CHROMIUM` to Chromium or Chrome.

To see today's topics without Telegram or Claude:

```bash
VLA_STATE_DIR=./state python -m vla collect
```

To try the whole thing without publishing, use your own bot and `VLA_DRY_RUN=1`.

## Where things are

| Module | What it does |
|---|---|
| `vla/app.py` | The service: jobs, drafts and what each one becomes |
| `vla/bot.py`, `vla/buttons.py` | The Telegram conversation |
| `vla/writer.py`, `vla/prompts/` | What Claude is asked and how its answer is checked |
| `vla/variety.py`, `vla/facts.py` | What repeats between posts, and figures without a source |
| `vla/publisher.py`, `vla/linkedin.py` | Publishing once, and LinkedIn's API |
| `vla/sources.py`, `vla/http.py` | Where topics come from, and how they're fetched |
| `vla/card.py`, `vla/cards/` | The image and the carousel |
| `vla/db.py` | State in SQLite. New columns go in `MIGRATIONS` |

To make it yours, change the logo and the colors in `vla/cards/`, and the settings in `deploy/env.example`.

## Reporting security issues

Please don't open a public issue. See [SECURITY.md](SECURITY.md). Never include real tokens, chat ids or hostnames in issues, pull requests or test fixtures.
