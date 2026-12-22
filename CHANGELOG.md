# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-12-22

Posts go out exactly once and when you choose, you can ask for the post you want, and they stop sounding alike.

### Added

- **Schedule a post.** "🕒 Programar" offers the next free slots (`VLA_PUBLISH_TIMES`) or takes a time in your words ("mañana 9:00", "jueves 10:15"). `/cola` shows what is waiting and what is scheduled.
- **Ask for a post.** `/idea` turns something you tell it into a post, a pasted link becomes a post about that page (add a hint next to it if you like), and `/temas` now has a button for each topic.
- **PDF carousels.** "📑 Carrusel" tells the same post in five to eight pages, drawn with your template and published through LinkedIn's Documents API.
- **It learns from your edits.** The first draft, your comments and the text you ended up publishing go into the next prompts as examples. `/estilo` keeps fixed rules for every post.
- **It stops repeating itself.** The agent looks at the latest posts for repeated openings, arrow lists, length and image layout, asks Claude for something different and checks that it complied.
- **Numbers without a source are flagged** in the draft, both in the text and in the image.
- **Easier edits.** Quick changes with one tap, reply to a draft to change it, undo the last change and recover a discarded or expired draft.
- **More sources**, all optional: your blog (`VLA_OWN_FEEDS`), releases of repos you follow (`VLA_WATCH_REPOS`) and other feeds (`VLA_TECH_FEEDS`).
- The LinkedIn permission is checked with LinkedIn every day, so a revoked one is noticed before you need it. After renewing it, the posts it had blocked come back with their buttons.
- One reminder, and only one, when a draft has been waiting for almost a day.

### Fixed

- **A post could be published several times.** If LinkedIn dropped the connection after receiving a post, one tap sent it up to six times. It is now sent once, and if there's no answer the agent asks you whether it's there.
- **What went out could differ from what you had seen**: a change that arrived right after your tap, a link card in place of an image that LinkedIn or Chromium had failed with, or an image Telegram never delivered. Now it's exactly what you approved, down to the file, or the agent asks you again.
- A restart while publishing left the post stuck forever. It now becomes a retry or a question, depending on whether it had already left for LinkedIn.
- "Another topic" dropped the draft before having a new one. Now the draft stays, with its buttons, whenever Claude, Telegram or the sources fail.
- A draft that didn't reach you because Telegram was down was lost. It's sent again.
- One of your repos never came back after its first post, or after you discarded it once. It does after two months, if it's still public.
- Long messages could be cut inside a tag, and Telegram rejected them.
- Feeds sent as gzip without asking (DeepMind's, at times) or longer than the limit are read.
- One malformed link in a page or a feed no longer takes down the draft or the whole source.
- On pages where `<article>` only wraps related links (DeepMind's blog), Claude was given those links instead of the text.
- Link cards could have a space before a full stop or a comma.
- A schedule between 02:00 and 02:59 ran over and over the night the clocks go forward, and twice the night they go back.
- Double taps no longer spend two Claude calls, and a question you never answered stops waiting after 12 hours.
- Stopping the service in the middle of something isn't reported as an error: it tells you what it left halfway when it starts again.

### Security

- The database, which holds the LinkedIn token, could be created readable by other users of the server (`0644`, behind a `0750` folder). It's now `0600`, and the first start fixes existing ones.
- Public-only requests check the IP again when connecting, so a host can't pass the check and then resolve to an internal address.
- Compressed answers, slow answers and feeds with their own XML entities can't exhaust memory or hold the agent.
- Text from Claude and from link cards loses invisible and direction-changing characters, and tokens are masked in log tracebacks too.
- The image description sent to LinkedIn (alt text) is the text on the image. It used to be written by Claude and never shown to you.
- Added [SECURITY.md](SECURITY.md) with the threat model and how to report a problem.

### Changed

- The default LinkedIn API version is `202611`.
- The scheduled draft no longer replaces one you've touched in the last 12 hours, and never one you asked for or haven't received.
- A service with a wrong setting stops and says which one, instead of restarting every 30 seconds.
- `vla check` also tests every source, asks LinkedIn about the permission and points out settings that don't do what they seem.
- The installer says which version it replaces and warns when Claude Code hasn't been updated in 45 days.
- CI also runs on Python 3.14, renders images and carousels with a real browser, and checks the installer and the systemd unit.

### Upgrading

```bash
git -C /root/vertice-linkedin-agent pull
bash /root/vertice-linkedin-agent/deploy/install.sh
```

No setting has to change. The database is upgraded on the first start and buttons in old messages keep working. If 0.1.0 marked a post as failed because LinkedIn didn't answer, the agent asks you whether it's there. Going back to 0.1.0 with the same database works too: publish or discard what's pending or scheduled first.

## [0.1.0] - 2026-10-31

- First version: topics from Hugging Face, GitHub, Hacker News, AI lab blogs and your own repos; drafts and images with Claude Code and Chromium; approval on Telegram; publishing with LinkedIn's Posts API; hardened systemd service and installer.

[0.2.0]: https://github.com/miguelmartt/vertice-linkedin-agent/releases/tag/v0.2.0
[0.1.0]: https://github.com/miguelmartt/vertice-linkedin-agent/tree/64d44e9
