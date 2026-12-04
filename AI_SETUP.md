# AI setup guide

You are an AI coding agent (for example Claude Code) setting up Work Cockpit on the user's Mac. Follow these steps in order. README.md has the human version of each step.

## Rules

- **Never ask the user to paste a secret into the chat.** That means Jira tokens, Google client secrets and refresh tokens. Give them the `security ... -w` command to run themselves (`-w` with no value makes it ask for the secret). If they paste one anyway, tell them to revoke it.
- Never commit `config.json` (it's gitignored) or any generated plist.
- Don't change the code to work around a missing permission. Guide the user to grant it.
- The cockpit must never create git branches. Don't add that.
- Ask before anything that changes the user's data: switching branches, marking mail read, recolouring events, moving Jira tickets.

## 1. Check what's installed

Run these and report what's missing:

```sh
sw_vers -productVersion
python3 --version            # 3.9 or newer
git --version; gh auth status
command -v nvim ghostty claude; ls /Applications | grep -iE 'ghostty|zed'
```

To fix anything missing (ask first): `brew install python git gh neovim`, `brew install --cask ghostty zed`, then the user runs `gh auth login` themselves (it's interactive; suggest `! gh auth login`).

Ask the user to confirm that their Google account is in **System Settings → Internet Accounts** with Calendars and Mail on, and that Calendar.app and Mail.app have synced.

## 2. Get the code

If you aren't already in the repo:

```sh
git clone https://github.com/Tarraf-softmind/work-cockpit.git ~/Desktop/Projects/work-cockpit
cd ~/Desktop/Projects/work-cockpit
```

## 3. config.json

- If the user has `config.json` from their old Mac, have them copy it into the folder. Then check that `repo_roots` points to where their repos live on this Mac.
- Otherwise, `cp config.example.json config.json` and fill it in **with the user**. Ask them for:
  - their work repo(s) on GitHub (`owner/name`). You can list candidates with `gh repo list --limit 50`
  - the folder their repos are cloned under
  - the integration branch (`dev`, `main`, ...) and the PR label that means "changes requested" (`gh label list -R owner/name`)
  - the Jira site URL
  - their Gmail label names. These must match exactly; you can see them with `sqlite3 ~/Library/Mail/V*/MailData/Envelope\ Index "select url from mailboxes"` once Full Disk Access is granted
  - the Claude prompts. `{key}` is replaced with the ticket key. If the prompt uses a skill (for example `/resolve-pr-reviews`), check it exists in `~/.claude/skills/`; if not, copy it from their old Mac or use a plain prompt.

Then validate it: `python3 work_cockpit.py --check` must print `Check ok`.

## 4. Jira token (the user does this)

Tell the user:
1. Create a token at https://id.atlassian.com/manage-profile/security/api-tokens
2. Run `security add-generic-password -U -s work-cockpit-jira -a THEIR_ATLASSIAN_EMAIL -w` and paste the token when asked.

Check that exactly one item exists: `security find-generic-password -s work-cockpit-jira` (it prints the account, not the secret). If there are stale items with the wrong account, delete them with `security delete-generic-password -s work-cockpit-jira -a WRONG_ACCOUNT`.

## 5. Install the login agent

```sh
./install.sh
```

It generates `~/Library/LaunchAgents/local.work-cockpit.plist` (with the current PATH, so `gh`, `claude`, `nvim` are found), starts the agent and opens http://cockpit.localhost.

If this Mac had an older agent under another label, remove it first: `launchctl list | grep -i cockpit`, then `launchctl bootout gui/$(id -u)/OLD_LABEL` and delete its plist.

## 6. Full Disk Access (the user does this)

If `install.sh` printed "One more step", walk the user through it:

1. **System Settings → Privacy & Security → Full Disk Access → +**, press **Cmd+Shift+G**, paste the path it printed (the real binary, e.g. `/opt/homebrew/Cellar/python@3.x/.../bin/python3.x`).
2. Make sure the switch is **ON**. Homebrew's Python is ad-hoc signed and the switch can flip off; ask them to check.
3. Run `launchctl kickstart -k gui/$(id -u)/local.work-cockpit`.

To check it worked: `curl -s http://cockpit.localhost/api/calendar | head -c 300` should return events, not "macOS blocked the read".

## 7. Google colours (optional, the user does the console part)

1. In Google Cloud Console: enable the **Google Calendar API**.
2. OAuth consent screen: **Internal** for a Workspace account. For personal Gmail, use **External** and add themselves as a test user (test sign-ins expire after 7 days).
3. Create an **OAuth client ID** of type **Desktop app**.
4. They run `security add-generic-password -U -s work-cockpit-google -a CLIENT_ID -w` and paste the secret when asked.
5. They right-click a calendar block in the page and click **Connect Google**.

To check it worked: `curl -s http://cockpit.localhost/api/gcolors | head -c 200` should contain `"colors"`.

## 8. Verify

```sh
for p in config calendar mail jira code prs gcolors; do
  printf '%-9s ' $p; curl -s -o /dev/null -w '%{http_code}\n' http://cockpit.localhost/api/$p
done
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: evil.com' http://127.0.0.1/api/config   # must be 403
```

Each `/api/*` should return 200. Then ask the user to open http://cockpit.localhost: the five lights in the header should be green. Ask them to click **mark read** on one mail (macOS will ask for Mail automation; they click Allow).

## Pitfalls

| Problem | Cause and fix |
|---|---|
| "macOS blocked the read" | Full Disk Access is on the wrong binary or switched off. It must be the realpath of the Python in the plist. After `brew upgrade python` the path changes: re-run `install.sh` and grant the new path. |
| Server doesn't answer on port 80 | Binding `127.0.0.1:80` needs root on macOS, so the server binds `0.0.0.0:80` and drops non-loopback clients. If port 80 is taken, it uses `cockpit.localhost:8765`. Check `~/Library/Logs/work-cockpit.log`. |
| Jira list empty, no error | A second Keychain item with the same service name hides the real one. Delete the extras. |
| Buttons can't find `gh`/`claude`/`nvim` | The agent's PATH was saved by `install.sh`. Re-run it from a shell where `command -v claude` works. |
| Google colours lag | Cached for 60 s. Switching back to the tab refreshes them, and `R` forces it. |

## Code map (if you need to change something)

- `work_cockpit.py`: the server.
  - **Data:** `calendar()`, `mail()`, `jira()`, `code()`, `prs()`, `gcolors()`.
  - **Actions** are in the `ACTIONS` dict (`act_*` functions). Each one validates its input.
  - **Routes** are in `ROUTES`. Results are cached through `cached(key, seconds, fn)`, and `?fresh=1` skips the cache.
  - **Self-check:** `--check` runs its asserts.
- `index.html`: the page. It reads `/api/config`, draws each card (`draw*` functions) and maps keys at the bottom.
- `install.sh`: generates and loads the launchd agent.

After changing code, run `python3 work_cockpit.py --check`, then `launchctl kickstart -k gui/$(id -u)/local.work-cockpit`.
