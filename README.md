# Daily Digest

A morning briefing of your unread Gmail: Claude reads every unread email, sorts it into sections, and lets you clear the whole inbox from one page.

<p align="center">
  <a href="https://studio.imbue.com/open?kind=app&amp;git_url=https://github.com/gnguralnick/daily-digest"><img alt="Open in Imbue Studio" height="64" src="https://img.shields.io/badge/Open%20in%20Imbue%20Studio-D8D1C0?style=for-the-badge"></a>
</p>

Or paste this into a workspace's chat:

    /install-app https://github.com/gnguralnick/daily-digest

![The morning digest: the emails that need you as full cards, each with its own to-do, action buttons and Keep / Archive / Trash choice](docs/images/digest-overview.png)

## Why you would want it

An inbox mixes the two emails that need you with forty that do not. Daily Digest
puts the ones that need you first, folds the rest into one line each, and turns
"read, decide, file" into a single click per email, without anything being
summarized out of reach.

## How to use it

Open **Daily Digest** from the desktop. The first digest is made when you ask for
it; after that it keeps itself current, re-reading your inbox every hour in the
background and dropping anything you have already dealt with elsewhere.

The page is sorted into sections, sized to how much each kind of mail deserves:

- **Needs you**: full cards for anything personal or with a to-do, with the
  email's own links as buttons ("RSVP", "View invoice", "Reschedule").
- **Work**: one line per pull request (GitHub's dozen notifications for one PR
  fold into a single entry with its state and a short activity timeline), then
  CI failures, infrastructure notices and issue trackers.
- **Reading**: one box per newsletter, every article listed with **Read later**.
- **Events**: every event from every email, deduplicated into one list by day.
- **Receipts**, **Notices** (security, travel, bills, ...), **Recruiting** and
  **Promotions**, one line per sender.

![Work and Reading: one line per pull request with its state, a CI failure, and a newsletter's articles with Read later](docs/images/digest-work-reading.png)

![Events from every email in one list by day, with the emails they came from](docs/images/digest-events.png)

Every line opens to the full email and its original. Each one has its own
**Keep / Archive / Receipts / Trash** choice and **Dismiss**: the choice is
applied to Gmail right away and the line falls off the page, with a count of
what is left. You can also reply to or forward an email from its card, hide a
sender whose mail you never want in the main list, and keep a reading list
that lasts across digests.

**View original** shows the real email in a locked-down frame: no scripts, no
remote images, no tracking pixels.

A worked example: a morning with 60 unread emails becomes two cards under
*Needs you* (a contractor asking to reschedule, a form to sign), three pull
requests under *Work*, two newsletters under *Reading* with their articles, a
dinner and a webinar under *Events*, and a dozen promotions on twelve lines.
Archive the promotions, file the receipts, mark one article Read later, and the
page says you are all caught up.

## What it needs

It runs only inside an Imbue Studio workspace.

- **Gmail**, connected in the workspace, with permission to read your mail and
  to change it (mark read, archive, trash, file under a label, send the
  replies and forwards you write from a card).
- **An AI model account**: it uses Claude (Haiku by default) through the
  workspace's signed-in Anthropic account to read each email. A full first
  digest costs about a cent per email; a refresh only reads mail it has not
  seen before.
- **GitHub, optional**: read access to your repositories lets it match a
  CI-failure email to its pull request. Without it, those emails show as
  ordinary lines.

If you have more than one Gmail account connected, list the ones to read in
`data/.apps/daily-digest/settings.json`, and they are merged into one digest:

```json
{"accounts": ["you@example.com", "you@work.example"]}
```

Receipts are filed under a Gmail label named `Receipts and invoices`; create it,
or set `DAILY_DIGEST_RECEIPTS_LABEL` to a label you already use.

## Ideas for making it yours

- Teach it your own categories: add a section for school, a club, or a client,
  in the instructions the model follows and in how the page is laid out.
- Change how often it refreshes (`DAILY_DIGEST_REFRESH_SECONDS`), or cap how
  many emails one run reads (`DAILY_DIGEST_MAX_EMAILS`).
- Send yourself a short summary of the *Needs you* section each morning.
- Add a "snooze until tomorrow" choice next to Keep and Archive.
- Feed **Read later** into the reading app you already use.

## License

MIT
