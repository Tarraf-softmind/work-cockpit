# Work Cockpit

Your workday on one local page: today's calendar, your Jira tickets, Gmail labels, your branch and PRs. It also has buttons that do the work, so you don't open five apps.

It runs on your Mac at **http://cockpit.localhost** and starts by itself when you log in. It's one Python file using only the standard library, plus one HTML page. There's nothing to `pip install`.

## What it does

| Card | What you see | What you can do |
|---|---|---|
| **Now** | The calendar block you're in, and its Jira ticket | Open Claude on that ticket (`W`) |
| **Your branch** | Branch, uncommitted files, ahead/behind, your PR and its checks | Switch to the ticket's branch, open Zed or nvim, resolve review comments with Claude |
| **Today** | A timeline of today's events, in their real Google colours | Click a ticket block to open Claude on it. Click any other block (or right-click any block) to recolour it in Google Calendar |
| **Tickets** | Your Jira to-do and review lists | Filters (project, status, type, priority, updated, text), move a ticket to Review |
| **Repo** | Worktrees, branches, your open PRs | Pull, prune merged branches, open "Resolve with Claude" for PRs labelled `status: changes-requested` |
| **Standup** | Yesterday, today and blockers, built from the above | Copy (`C`) |
| **Mail** | Unread mail per Gmail label, plus General (mail with no label) | Mark one read, or mark a whole tab read |
| **Week ahead** | The next 7 days | Click a ticket to open Claude on it |

Mac notifications tell you 2 minutes before a block starts, and when your PR gets a review, a failed check, the changes-requested label or a merge.

**Keys:**

| Key | Does |
|---|---|
| `W` | Open Claude on the current ticket |
| `S` | Switch to the current ticket's branch |
| `Z` | Open the repo in Zed |
| `T` | Open nvim in the repo (Ghostty) |
| `P` | Open your PR |
| `K` | Recolour the current block |
| `F` | Jira filters |
| `G` | General mail |
| `M` | Mark the open mail tab read (press twice) |
| `C` | Copy standup |
| `R` | Refresh everything |
| `?` | All keys |

The cockpit **never creates branches**. It only switches to branches that already exist.

## How it gets its data

Everything is read from your own Mac, so there are no extra logins except Jira and (optionally) Google:

| Data | Comes from | Needs |
|---|---|---|
| Calendar | macOS Calendar's database (Google syncs into it) | Full Disk Access |
| Mail | Apple Mail's database (Gmail labels sync into it) | Full Disk Access; Automation (to mark read) |
| Code, PRs | `git` and `gh` | `gh auth login` |
| Jira | Jira REST API | An API token in your Keychain |
| Event colours | Google Calendar API | A one-time Google sign-in (optional) |

Ticket keys like `ABC-123` are picked up from **calendar event titles** and mail subjects. Put the ticket key in your calendar block's title and the cockpit links it.

---

## Install, step by step

### 1. Things you need

- macOS, with your Google account added in **System Settings → Internet Accounts** and **Calendars** and **Mail** turned on for it. Open Calendar.app and Mail.app once and let them sync.
- Homebrew. Then run:
  ```sh
  brew install python git gh neovim
  brew install --cask ghostty zed
  gh auth login
  ```
- The [Claude Code](https://claude.com/claude-code) CLI (`claude`), if you want the Claude buttons.
- Your repos cloned somewhere under one folder, for example `~/Desktop/Projects`.

### 2. Get the code

```sh
git clone https://github.com/Tarraf-softmind/work-cockpit.git ~/Desktop/Projects/work-cockpit
cd ~/Desktop/Projects/work-cockpit
```

### 3. Your settings

```sh
./install.sh
```

The first run creates `config.json` and stops. Open it and fill it in (see [Config](#config) below): your repo, Jira site and Gmail label names. `config.json` stays on your Mac; git ignores it.

### 4. Jira token

1. Make a token at https://id.atlassian.com/manage-profile/security/api-tokens.
2. Store it in your Keychain. The command asks for the token, so it never shows up in your shell history:
   ```sh
   security add-generic-password -U -s work-cockpit-jira -a you@company.com -w
   ```
   Use your Atlassian email for `-a`. Paste the token when it asks.

Don't paste tokens into chats or files. If you ever did, revoke that token and make a new one.

### 5. Start it

```sh
./install.sh
```

This checks your settings, creates the login agent (`~/Library/LaunchAgents/local.work-cockpit.plist`), starts it and opens the page. You can run it again any time: after editing `config.json`, moving the folder or upgrading Python.

### 6. Full Disk Access

The calendar and mail cards say **"macOS blocked the read"** until Python is allowed to read them. `install.sh` prints the exact path and opens the right settings page:

1. **System Settings → Privacy & Security → Full Disk Access**, then click **+**.
2. Press **Cmd+Shift+G**, paste the path `install.sh` printed (it looks like `/opt/homebrew/Cellar/python@3.x/.../bin/python3.x`), and add it.
3. **Make sure its switch is ON.** Homebrew's Python is not signed by Apple, so the switch sometimes turns itself off. Check it.
4. Restart the cockpit:
   ```sh
   launchctl kickstart -k gui/$(id -u)/local.work-cockpit
   ```

### 7. The first click asks for permissions

- **Mark mail read:** macOS asks to let Python control Mail. Click **Allow**.
- **Notifications:** if none show up, allow notifications for **Script Editor** in **System Settings → Notifications**.

### 8. Google colours (optional)

This is only needed to recolour events. Showing their colours needs it too, because macOS Calendar doesn't store Google's event colours.

1. Go to https://console.cloud.google.com, create a project (or pick one) and **enable the Google Calendar API**.
2. **APIs & Services → OAuth consent screen**:
   - Google Workspace account: choose **Internal**. That's it.
   - Personal Gmail: choose **External**, and add yourself under **Test users**. Test-mode sign-ins expire after 7 days. Publish the app (you'll get an "unverified" warning, which is fine for your own use) if you want it to last.
3. **Credentials → Create credentials → OAuth client ID → Desktop app.** Copy the client ID and secret.
4. Store them (the command asks for the secret):
   ```sh
   security add-generic-password -U -s work-cockpit-google -a YOUR_CLIENT_ID -w
   ```
5. In the cockpit, right-click any calendar block and choose **Connect Google**, then accept. Done. The refresh token is saved in your Keychain as `work-cockpit-google-token`.

### 9. The Claude buttons

These open Ghostty in your repo and run `claude` with a prompt from `config.json`:

- `claude_ticket_prompt` (default `Work on Jira ticket {key}`). If you have your own skill, use it, for example `/my-ticket-skill {key}`.
- `claude_resolve_prompt` (default `/resolve-pr-reviews`). This needs a `resolve-pr-reviews` skill in `~/.claude/skills/`. Use a plain prompt if you don't have one.

---

## Config

`config.json` (copy of `config.example.json`):

| Key | Meaning |
|---|---|
| `repo_roots` | Folders to search for your work repo's checkouts and worktrees |
| `work_repos` | GitHub `owner/name` of the repo(s) to show. Only these appear |
| `base_branch` | Branch your feature branches come from (for "behind" and merged checks) |
| `changes_label` | PR label that means "changes requested" and shows the Resolve button |
| `jira_site` | `https://your-company.atlassian.net` |
| `jira_todo_jql`, `jira_review_jql` | The two ticket lists |
| `mail_labels` | Gmail label name → colour. The names must match your Gmail labels exactly |
| `workday` | `["08:00", "17:30"]`, the timeline's range |
| `skip_calendars` | macOS calendars to hide |
| `claude_ticket_prompt` | Prompt for "Claude on ticket". `{key}` becomes the ticket key |
| `claude_resolve_prompt` | Prompt for "Resolve with Claude" |
| `port` | `80` gives `http://cockpit.localhost`. If port 80 is taken it falls back to `8765` |

After editing, restart it: `launchctl kickstart -k gui/$(id -u)/local.work-cockpit`.

---

## Moving to a new Mac

Checklist:

1. On the new Mac, do steps **1 and 2** above.
2. Copy your `config.json` from the old Mac into the folder. It isn't in git. If the new Mac keeps repos in a different folder, change `repo_roots`.
3. Store the Jira token again (**step 4**). Keychain items don't move unless you use iCloud Keychain, and these are local items.
4. Run `./install.sh` (**step 5**) and give Full Disk Access (**step 6**).
5. Google: store the same client ID and secret again (**step 8.4**) and click **Connect Google** once more.
6. Copy your Claude skills (`~/.claude/skills/`) if your prompts use them.
7. Open http://cockpit.localhost. All five lights in the header should be green.

Or open Claude Code in this folder and say: **"read AI_SETUP.md and set this up"**.

### What was done to make it work on the first Mac

So you know what to expect:

- The Google account was added to macOS Internet Accounts (Calendar and Mail), and the Gmail labels show up as Mail folders.
- `gh auth login` was done for GitHub.
- A Jira API token was saved in Keychain as `work-cockpit-jira`. An older placeholder item with the same name had to be **deleted first**, because it hid the real one (see Troubleshooting).
- Full Disk Access was given to the **real** Homebrew Python binary, not the `/opt/homebrew/bin/python3` link. Its switch kept turning off and had to be turned on again.
- A Google OAuth Desktop client was created, saved in Keychain and connected from the page.
- Mail Automation was allowed on the first "mark read".
- The Claude skills used by the prompts were already in `~/.claude/skills/`.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| "macOS blocked the read" | Full Disk Access is missing or switched off for the real Python binary (step 6). After `brew upgrade python`, the binary path changes: re-run `./install.sh` and add the new path. |
| Jira says "refused the login" | Wrong email or token. Store it again with `-U` (step 4). |
| Jira shows nothing, no error | Check for several Keychain items: `security find-generic-password -s work-cockpit-jira`. Delete the extra one with `security delete-generic-password -s work-cockpit-jira -a THE_WRONG_ACCOUNT`, then store it again. |
| Page doesn't open | `tail ~/Library/Logs/work-cockpit.log`. If port 80 is busy it falls back to http://cockpit.localhost:8765. |
| Colours changed in Google don't show | Google syncs to the cockpit within a minute. Switching back to the tab refreshes them, and `R` forces it. |
| No ticket on a calendar block | Put the Jira key (e.g. `ABC-123`) in the event title. |
| Mail tab is empty | `mail_labels` names must match Gmail exactly, and Mail.app must have synced. |
| Claude/terminal buttons do nothing | Check that Ghostty is installed and `claude` is on your PATH, then re-run `./install.sh` (it saves your PATH into the agent). |

## Security

- It only answers requests from your own Mac. Other machines on the network are dropped, and unknown `Host` headers are refused.
- Buttons go through a fixed list of actions. Each one checks its input (ticket keys, worktree paths, branch names) and runs commands without a shell.
- Secrets live in the macOS Keychain, never in files. Calendar and mail are read-only. The only things it writes are: marking mail read in Mail.app, Jira transitions, Google event colours, and git switch/pull/prune.

## Uninstall

```sh
launchctl bootout gui/$(id -u)/local.work-cockpit
rm ~/Library/LaunchAgents/local.work-cockpit.plist
security delete-generic-password -s work-cockpit-jira
security delete-generic-password -s work-cockpit-google
security delete-generic-password -s work-cockpit-google-token
```

## Check

```sh
python3 work_cockpit.py --check
```
