# vertice-linkedin-agent

[Leer en español](README.es.md)

A LinkedIn agent that runs on your VPS as a systemd service. It finds AI and developer news, drafts a post with Claude Code, makes an image or a carousel for it in your style and sends it to you on Telegram. Only what you approve reaches your profile, right then or at the time you pick.

I built it for the [VérticeDev](https://verticedev.es) LinkedIn profile and I'm sharing it as is, under the MIT license. Its messages and posts are in Spanish. [What changes in each version](CHANGELOG.md).

- **Finds** news every three hours: trending models on Hugging Face, new GitHub repos gaining stars, the Hacker News front page, AI lab blogs (OpenAI, Google DeepMind, Google AI, Hugging Face and Mistral) and your own open source repos. If you want, also your blog, other media and the releases of repos you follow.
- **Drafts** on Monday, Wednesday and Friday at 08:30 with Claude Code and your subscription, not the API. Claude picks a topic from the best of each kind, reads the page or the README and writes the post without hype or invented numbers.
- **Writes what you ask for**: tell it an idea with `/idea`, paste a link or pick a topic from the list.
- **Doesn't always sound the same.** It looks at your latest posts and, if a catchphrase, the arrow list, the length or the image layout keeps coming back, the next one has to change it.
- **Learns from you.** It compares each draft with what you ended up publishing and shows that to Claude for the next ones. `/estilo` sets fixed rules.
- **Flags numbers without a source.** If the post or its image has a figure that isn't in the source material, it tells you before you publish.
- **Makes the image or the carousel.** Claude picks the layout and writes what goes on it; an HTML template in your style shapes it and headless Chromium turns it into a 1080 × 1350 PNG or a PDF with one sheet per page.
- **Publishes once** with LinkedIn's official API. If LinkedIn doesn't answer after receiving the post, the agent doesn't send it again: it asks you whether it's there.

Python standard library only (3.9+), SQLite and Telegram long polling: no dependencies and no open ports.

## How it works

```
every 3 h ──── collect ─ Hugging Face · GitHub · Hacker News · AI blogs · your repos → scored topics
Mon, Wed, Fri ─ draft ─ shortlist (or something of yours) → Claude picks, writes and designs the image
               → HTML template → Chromium → PNG or PDF → Telegram, with its buttons
Publish ────── now or at its time → image or PDF upload → Posts API → link to the post
daily ──────── LinkedIn permission, a reminder if a draft is waiting, and cleanup
```

Scores only rank topics within their kind: trending score on Hugging Face, stars per day on GitHub and points on Hacker News. AI and developer topics weigh more. Claude gets the three best of each kind, your latest posts and what you discarded, so it doesn't repeat itself.

At most one automatic post a week is about your own work (repos and articles). New releases and recent articles come first, then the repo that has gone longest without a post. The same repo comes back after two months, or two weeks if it has a new release, as long as it's still public.

## On Telegram

| Command | What it does |
|---|---|
| `/borrador` | Drafts a post now |
| `/idea` | A post about something you tell it |
| `/temas` | What it has found: pick a number and it writes the post |
| `/repos` | Write about one of your repos |
| `/cola` | What is waiting for you and what is scheduled |
| `/estilo` | Rules for every post |
| `/recoger` | Look for news now |
| `/linkedin` | Connect LinkedIn or renew its permission |
| `/estado` | Permission, next draft, topics and Claude usage |
| `/cancelar` | Forget the answer it was waiting for |
| `/ayuda` | Everything you can do |

You can also paste a link, with a hint next to it ("focus on the price").

Each draft arrives with its buttons:

| Button | What it does |
|---|---|
| 🚀 Publicar (publish) | Publishes it now |
| 🕒 Programar (schedule) | Offers the next free slots, or takes a time in your words ("jueves 10:15") |
| ✏️ Cambios (changes) | Say what to change, pick a quick change or paste the corrected text. Replying to the draft does the same |
| 🎨 Otra imagen (another image) | Another layout or headline for the same text |
| 📑 Carrusel (carousel) | The same post told in a five to eight page PDF |
| 🔀 Otro tema (another topic) | Looks for another one. The draft stays until it has it |
| ↩️ Versión anterior (previous version) | Undoes the last change |
| 🗑 Descartar (discard) | Drops it, and you can get it back |

An automatic draft expires when the next one arrives, unless you've touched it in the last 12 hours, and you can still get it back. What you ask for (an idea, a link, a topic or a repo) never expires.

## When something fails

- **LinkedIn doesn't answer after receiving the post.** The permission these apps get can publish but not read posts, so the agent can't check. It asks you, and never repeats it on its own.
- **The service restarts halfway through publishing.** If the post had already left for LinkedIn, it asks you; if not, it lets you retry.
- **The service was down at the scheduled time.** If more than an hour has passed, it doesn't publish late: it asks you.
- **LinkedIn rejects the image, the carousel or the link card.** Nothing else goes out in its place: the agent shows you how the post would look with just the text and asks you.
- **Telegram is down.** Drafts and questions that didn't reach you are sent again when it's back. If only the image is missing, the draft can't be published until you've seen it.
- **Claude fails or hits the daily cap.** The draft you had is still there, with its buttons.

## Security

- **Nothing is published without you.** The publish and schedule buttons are tied to the exact text and image you were looking at. If they change afterwards, nothing goes out, and what does go out is the same file you saw, not a new one.
- **Only you** can use the bot: your user, in your private chat with it.
- **Everything from outside is untrusted.** Pages, READMEs and feeds are read as data, trimmed and never executed. URLs that come from outside are only fetched if they go to a public IP, after every redirect and at connection time too.
- **Claude has no tools**: no file, network or command access, in an empty folder and with only its own token.
- **The image runs nothing.** The text is escaped into a template of ours, with the fonts inside the page and a `default-src 'none'` CSP: no scripts, no network.
- **Secrets stay in.** The LinkedIn code you paste is deleted from the chat, and tokens are masked in the log and in errors. The database, which holds the LinkedIn token, can only be read by the service user.
- **Sandboxed systemd service**: its own user, it only writes to its state folder and can't run anything from it except Claude Code.

More detail, and how to report a problem, in [SECURITY.md](SECURITY.md).

## Setup

### 1. On your computer

1. **Telegram bot.** Create a new one with @BotFather (don't reuse another agent's bot: Telegram only lets one process read its messages). Send it a private message and get your id from `https://api.telegram.org/bot<TOKEN>/getUpdates` (`message.chat.id`).
2. **Claude Code.** `claude setup-token` creates a long-lived token for your subscription: that's `CLAUDE_CODE_OAUTH_TOKEN`. You can use the same one as in other agents.
3. **LinkedIn app.** Create one at [LinkedIn Developers](https://www.linkedin.com/developers/apps) (it asks for a company page of yours). Under **Products**, add "Share on LinkedIn" and "Sign In with LinkedIn using OpenID Connect". Under **Auth**, add the redirect URL: any https page of yours, for example `https://your-domain.com/linkedin/callback`. A 404 is fine, because you'll only copy its address. Note down the Client ID and the Client Secret.

### 2. On the VPS (as root)

Meant for AlmaLinux 9. On another systemd distribution, what changes is how you install Chromium.

```bash
git clone https://github.com/miguelmartt/vertice-linkedin-agent.git /root/vertice-linkedin-agent
bash /root/vertice-linkedin-agent/deploy/install.sh
dnf install -y epel-release && dnf install -y chromium-headless   # for the images
runuser -u vla -- env HOME=/var/lib/vertice-linkedin-agent bash -c 'curl -fsSL https://claude.ai/install.sh | bash'
nano /etc/vertice-linkedin-agent/env      # your details and tokens
bash /root/vertice-linkedin-agent/deploy/install.sh   # checks everything and starts it
journalctl -u vertice-linkedin-agent -f
```

### 3. On Telegram

1. Send `/linkedin`, open the link and accept.
2. LinkedIn takes you to your redirect URL. Copy the whole address and paste it to the bot: it deletes your message and keeps the permission.
3. Send `/borrador` for the first post.

The LinkedIn permission lasts 60 days, and LinkedIn doesn't give these apps automatic renewal. The agent reminds you 7 and 2 days before it expires; renewing it means sending `/linkedin` again.

### Updating

```bash
git -C /root/vertice-linkedin-agent pull
bash /root/vertice-linkedin-agent/deploy/install.sh
```

The database adapts itself and your settings aren't touched. Claude Code doesn't update on its own, because the service can't modify it: to bring it up to date, run its install command above again (the `runuser` one).

## Settings

They are all documented in [`deploy/env.example`](deploy/env.example), in Spanish. The ones you're most likely to change:

| Variable | What for |
|---|---|
| `VLA_DRAFT_SCHEDULE` | When a draft arrives (`mon,wed,fri 08:30`) |
| `VLA_PUBLISH_TIMES` | Times offered by "Programar" (`09:00,13:00,18:00`) |
| `VLA_GITHUB_OWNERS` | Your GitHub users or organizations |
| `VLA_OWN_FEEDS` | Your blog's feed: your articles are topics too |
| `VLA_WATCH_REPOS` | Other people's repos whose new releases interest you |
| `VLA_TECH_FEEDS` | Feeds from tech media or blogs |
| `VLA_CARD_BRAND`, `VLA_SITE_URL` | The brand and site shown on the image |
| `VLA_LLM_MAX_CALLS_PER_DAY` | Daily cap on Claude calls (15) |
| `VLA_DRY_RUN` | With `1`, everything works the same but "Publicar" doesn't reach LinkedIn |

The logo is `vla/cards/logo.svg`: replace it with yours. Colors and type live in `vla/cards/card.css` (Geist, OFL license). Without Chromium, or with `VLA_IMAGES=0`, posts carry the link card.

## Command line

On the VPS, the installer adds a `vla` shortcut that runs as the service user and with its settings:

```bash
vla check            # settings, connections and sources (--claude: also one real call)
vla collect          # looks for news and prints the topics, without Claude or Telegram
vla draft            # drafts a post and sends it to Telegram
vla status           # status
```

On your computer, the same with `python -m vla --env-file my.env <command>` from the repository folder.

## Known limits

- **No metrics.** Reading the views and reactions of your posts takes a permission (`r_member_postAnalytics`) that LinkedIn doesn't give to self-service apps.
- **The agent keeps the schedule.** LinkedIn's API can't schedule posts: if the service is down at that time, it asks you when it's back.
- The API doesn't generate link previews. With an image or a carousel, the link goes in the text; without them, the agent builds the card with the page's title, description and image (`og:image`) and shows it to you with the draft.
- The number check compares figures, not meaning: it won't catch a real figure explained wrong, or one written in words. Read the post before you publish it.
- LinkedIn retires each API version after a year. The agent warns you when the one in `VLA_LINKEDIN_VERSION` is ten months old.
- A draft takes one Claude call, or two if the first answer breaks the rules.
- Without a token, GitHub's API allows 60 requests an hour: plenty for a search every three hours with a few repos.

## Tests

```bash
python -m unittest discover -s tests -t .
```

No network and no tokens: they use fakes for Telegram, Claude, Chromium, LinkedIn and the sources. They cover the whole journey, every way publishing can fail, the upgrade from 0.1.0 and the security cases. With `VLA_TEST_CHROMIUM=<path to Chromium or Chrome>` they also render the images and the carousel for real. CI runs them on Python 3.9, 3.12 and 3.14.

Want to change something? Start with [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE) © 2026 VerticeDev
