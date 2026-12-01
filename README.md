## Easily Deploy to Heroku

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/drive/1s86kjrlOsdTos0M0BStvKmUiOovHoVjK)

## Admin panel

Open `https://<your-domain>/admin` and sign in with `ADMIN_USERNAME` / `ADMIN_PASSWORD`.

| Section | What you can change |
| --- | --- |
| Overview | uptime, bots, file counts, quick actions |
| Media | search, edit title/collections, delete, bulk actions |
| Collections | keyword/regex rules, default collection, re-apply to old files |
| Bot | caption prefix/suffix, block forwarding, delete timer, messages, owner, source channels, bot token, API id/hash, extra bots |
| Force subscribe | many channels, **Normal** or **Request** mode, invite links, on/off |
| Access | frontend-only access (allowed sites), page-size cap, thumbnail cache |
| Site users | create, set expiry, reset password, delete |
| System | restart, update and restart, admin account, logs |

Settings are stored in MongoDB (`settings` collection) and apply immediately. Bot token, API id/hash and extra bots are read at startup, so restart after changing them. Anything you never touch keeps coming from the environment.

### Frontend-only access
Requests must come from a site listed under **Access** (`Origin`, or `Referer` for images and video tags). Other sites get `403`. The home page `/` and `/admin` are not blocked. This stops other websites in a browser; a script that fakes headers is not stopped by header checks.

### Force subscribe
Add the bot as admin to each channel (with the "Invite users" right), then add the channel in the panel. In **Request** mode a pending join request counts as joined.
