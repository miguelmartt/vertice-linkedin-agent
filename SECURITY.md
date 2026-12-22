# Security

## Reporting a vulnerability

Please report it privately: **Security → Report a vulnerability** on this repository or, if you don't see that button, through the contact section at [verticedev.es](https://verticedev.es/#contacto). Don't open a public issue, and don't include real tokens, chat ids or hostnames in the report.

Fixes are released as a new version and noted in [CHANGELOG.md](CHANGELOG.md). Only the latest version gets them.

## Threat model

The agent holds a token that can publish on your LinkedIn profile, reads pages written by strangers and lets a language model write in your name. It's built around these assumptions.

### Untrusted input

- **Everything it reads**: Hacker News titles and links, feeds, web pages, model cards, READMEs and release notes, including the ones from links you paste.
- **What Claude writes.** Any of the above can try to steer it (prompt injection), or it can simply be wrong.
- **Telegram updates.** Anyone can message the bot.

### What protects what

| Risk | Mitigation |
|---|---|
| Something is published that you didn't approve | Publishing and scheduling need a button that carries a fingerprint of the exact text and image (or link card) it was shown with. The fingerprint is checked again after the post is locked for publishing, so a later change voids the approval. |
| Something goes out in place of what you approved | The files are saved when the draft is shown and those are the ones uploaded: nothing is drawn, downloaded or read from the source again. If one is missing or LinkedIn refuses it, the draft comes back to you. If Telegram didn't deliver the image, the draft has no publish button. The image description sent to LinkedIn is the text you can read on the image, and invisible characters are removed from everything the model writes. |
| A post is published twice | A post is claimed atomically in the database, and the request that creates it is never repeated once it may have reached LinkedIn. If the outcome is unknown, only you can close it or send it again. |
| Someone else drives the bot | Updates are only handled when both the chat and the sender are `VLA_TELEGRAM_CHAT_ID` (your private chat). |
| Someone links their own LinkedIn account | The authorization `state` is random, single-use, expires in 30 minutes and is compared in constant time. |
| A link makes the agent call your internal network | URLs from outside are only fetched over http(s) to hosts whose addresses are all public. It's checked before the request, after every redirect and against the address it actually connected to. |
| A page or a feed exhausts the server | Size, time and decompression limits, and a memory limit on the service. A feed that declares its own XML entities is refused by the parser before any of them is expanded. |
| The model gets tools | Claude Code runs with `--tools ""`, no MCP, no user or project settings, no session persistence and in an empty working directory. It answers with a fixed JSON schema that is validated and trimmed. |
| The model's text runs in Chromium | Text is HTML-escaped into a fixed template. The page has a `default-src 'none'` policy, embeds its own fonts and is opened without network access and without tokens in the environment. |
| Secrets leak to other programs | Claude Code only gets its own token, and Chromium none. |
| Secrets leak in logs or messages | Telegram, LinkedIn, GitHub and Claude tokens, OAuth codes and `Authorization` headers are redacted from errors, messages and tracebacks. `Authorization` isn't forwarded on redirects to another host. The message with the LinkedIn code is deleted from the chat. |
| Other users of the server read the token | The database is `0600`, its folder `0750` and the settings file `root:vla 0640`. |
| The service is compromised | systemd sandbox: dedicated user, read-only system, writes only to its state folder, `NoExecPaths` on that folder except Claude Code (which is read-only), no capabilities, restricted syscalls, address families and namespaces. |
| The settings file is interpreted as code | It's read as data by systemd and by `python -m vla --env-file`, never sourced by a shell. |

### Least-privilege credentials

- **LinkedIn:** `openid`, `profile` and `w_member_social`. It can publish as you and read your name, but not your posts, messages or contacts. It lasts 60 days.
- **GitHub (optional):** a token without any permission, only to raise the API's rate limit.
- **Claude:** a subscription token from `claude setup-token`, with a daily call cap enforced by the agent.
- **Telegram:** a bot token used only for long polling. No webhook and no open port.

### Known limits

- **You are the last check.** Claude can misread a source. The agent flags figures that aren't in the material, but not a true figure explained wrong. Read the draft before you tap "Publicar".
- **Whoever controls your Telegram account can publish.** Turn on two-step verification there.
- **The LinkedIn token is stored unencrypted**, protected by file permissions: `root` on the server can read it. Revoke it from LinkedIn (Settings → Data privacy → Permitted services) if the server is compromised.
- **Chromium runs with `--no-sandbox`**, because the service can't create namespaces. It only opens the agent's own template.
- **The systemd sandbox covers the service, not the `vla` command.** What you run by hand uses the same unprivileged user, but without the rest of the restrictions.
