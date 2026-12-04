#!/usr/bin/env python3
"""Work cockpit: your workday on one local page, with buttons that do the work.

Every request reads straight from this Mac, no AI:
  calendar  macOS Calendar database (read-only; your Google calendar syncs into it)
  mail      Apple Mail database (read-only; your Gmail labels sync into it)
  code      git + GitHub CLI, limited to your work repos (WORK_REPOS)
  jira      Jira REST API, with a token kept in your Keychain
  google    Google Calendar API, only to recolour events (sign in once from the page)

  python3 work_cockpit.py          serve on http://cockpit.localhost (port 80, else 8765)
  python3 work_cockpit.py --open   same, and open it in the browser
  python3 work_cockpit.py --check  run the self-check

Your own settings live in config.json (copy config.example.json). Secrets live in the macOS Keychain:
Jira, once:   security add-generic-password -s work-cockpit-jira -a YOUR_ATLASSIAN_EMAIL -w
Google, once: security add-generic-password -s work-cockpit-google -a OAUTH_CLIENT_ID -w
See README.md for the full setup.
"""
import base64, json, os, re, secrets, shutil, sqlite3, subprocess, sys, threading, time
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home()
HERE = Path(__file__).resolve().parent
HOSTNAMES = ("cockpit.localhost", "127.0.0.1", "localhost")
CONFIG_FILE = HERE / "config.json"


def load_config():
    """config.json holds your own settings (not committed); config.example.json is the template."""
    path = CONFIG_FILE if CONFIG_FILE.exists() else HERE / "config.example.json"
    return json.loads(path.read_text())


C = load_config()
REPO_ROOTS = [Path(os.path.expanduser(p)) for p in C["repo_roots"]]  # git checkouts directly inside these folders
WORK_REPOS = C["work_repos"]                      # only these show up; private repos stay out
BASE_BRANCH = C.get("base_branch", "dev")         # the branch your team merges into
CHANGES_LABEL = C.get("changes_label", "status: changes-requested")
JIRA_SITE = C["jira_site"].rstrip("/")
JIRA_TODO = C["jira_todo_jql"]
JIRA_REVIEW = C["jira_review_jql"]
MAIL_LABELS = list(C["mail_labels"])              # Gmail labels to show, in order
CLAUDE_TICKET = C.get("claude_ticket_prompt", "Work on Jira ticket {key}")
CLAUDE_RESOLVE = C.get("claude_resolve_prompt", "/resolve-pr-reviews")
PORTS = [C.get("port", 80), 8765]
INBOXISH = ("INBOX", "[Gmail]/All Mail", "[Gmail]/Important", "[Gmail]/Starred")  # not "labels" for General
CALENDAR_DB = HOME / "Library/Group Containers/group.com.apple.calendar/Calendar.sqlitedb"
SKIP_CALENDARS = tuple(C.get("skip_calendars", ["Found in Mail", "Found in Natural Language", "Scheduled Reminders", "Birthdays"]))
APPLE_EPOCH = 978307200  # Core Data dates count seconds from 2001-01-01
KEY = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")
KEY_FULL = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
GCOLORS = {"1": "Lavender", "2": "Sage", "3": "Grape", "4": "Flamingo", "5": "Banana", "6": "Tangerine",
           "7": "Peacock", "8": "Graphite", "9": "Blueberry", "10": "Basil", "11": "Tomato"}
GOOGLE_SCOPE = "https://www.googleapis.com/auth/calendar.events"

# set by set_port() once the server is bound
ORIGINS, HOSTS, BASE_URL, REDIRECT = set(), set(), "", ""


def set_port(port):
    global ORIGINS, HOSTS, BASE_URL, REDIRECT
    suffix = "" if port == 80 else f":{port}"
    HOSTS = {h + suffix for h in HOSTNAMES}
    ORIGINS = {"http://" + h for h in HOSTS}
    BASE_URL = f"http://cockpit.localhost{suffix}"
    REDIRECT = f"http://127.0.0.1{suffix}/oauth/google"  # Google accepts loopback redirects for desktop clients


# ---------- helpers ----------

def run(args, cwd=None, timeout=20):
    try:
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def run_full(args, timeout=60):
    """Run a command for an action; return (ok, combined output)."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)


def git(path, *args):
    return run(["git", "-C", str(path), *args])


def osascript(lines, *argv, timeout=120):
    """Run AppleScript with values passed as argv, never pasted into the script."""
    return run_full(["osascript", *[x for l in lines for x in ("-e", l)], *map(str, argv)], timeout=timeout)


def notify(title, text):
    osascript(["on run argv", "display notification (item 2 of argv) with title (item 1 of argv) sound name \"Glass\"", "end run"],
              title, text, timeout=10)


def ghostty(path, *cmd):
    return run_full(["open", "-na", "Ghostty", "--args", f"--working-directory={path}", "-e", *cmd])


def claude_bin():
    return shutil.which("claude") or str(HOME / ".local/bin/claude")


def keychain(service):
    """(account, secret) stored under a Keychain service, or None."""
    attrs = run(["security", "find-generic-password", "-s", service]) or ""
    acct = re.search(r'"acct"<blob>="([^"]*)"', attrs)
    secret = run(["security", "find-generic-password", "-s", service, "-w"])
    return (acct.group(1), secret) if acct and secret else None


_cache = {}


def cached(key, seconds, fn):
    # ponytail: one in-process cache; enough for one person refreshing every minute
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < seconds:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def ro(path):
    return closing(sqlite3.connect(f"file:{urllib.parse.quote(str(path))}?mode=ro", uri=True, timeout=5))


def local_iso(apple_seconds):
    return datetime.fromtimestamp(apple_seconds + APPLE_EPOCH).astimezone().isoformat(timespec="minutes")


def http_json(url, data=None, headers=None, method=None):
    body = None if data is None else (data if isinstance(data, bytes) else json.dumps(data).encode())
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


# ---------- calendar ----------

def gcal_id(external_id):
    """Google calendar id from the CalDAV path the Mac stores: /calendar/dav/<id>/events/."""
    parts = (external_id or "").split("/")
    return urllib.parse.unquote(parts[3]) if len(parts) > 3 and parts[2] == "dav" else ""


def calendar(back=4, ahead=7):
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    a = (today - timedelta(days=back)).timestamp() - APPLE_EPOCH
    b = (today + timedelta(days=ahead)).timestamp() - APPLE_EPOCH
    skip = ",".join("?" * len(SKIP_CALENDARS))
    cols = "i.unique_identifier, c.title, c.external_id, c.color"
    q = f"""
      SELECT i.ROWID, i.summary, i.start_date, i.end_date, i.all_day, {cols}
        FROM CalendarItem i JOIN Calendar c ON c.ROWID = i.calendar_id
       WHERE i.has_recurrences = 0 AND i.start_date < ? AND i.end_date > ? AND c.title NOT IN ({skip})
      UNION ALL
      SELECT i.ROWID, i.summary, coalesce(o.occurrence_start_date, o.occurrence_date), o.occurrence_end_date, i.all_day, {cols}
        FROM OccurrenceCache o JOIN CalendarItem i ON i.ROWID = o.event_id JOIN Calendar c ON c.ROWID = i.calendar_id
       WHERE i.has_recurrences = 1 AND coalesce(o.occurrence_start_date, o.occurrence_date) < ?
         AND o.occurrence_end_date > ? AND c.title NOT IN ({skip})
      ORDER BY 3"""
    with ro(CALENDAR_DB) as db:
        rows = db.execute(q, (b, a, *SKIP_CALENDARS, b, a, *SKIP_CALENDARS)).fetchall()
        synced = db.execute("SELECT max(last_modified) FROM CalendarItem").fetchone()[0]
    events = []
    for rid, title, s, e, all_day, uid, cal, ext, color in rows:
        title = (title or "(no title)").strip().splitlines()[0]
        key = KEY.match(title)
        if all_day:  # all-day dates are stored as UTC midnight
            day = datetime.fromtimestamp(s + APPLE_EPOCH, timezone.utc).date().isoformat()
            begin = end = day
        else:
            begin, end = local_iso(s), local_iso(e)
        events.append({"id": f"{rid}-{int(s)}", "title": title, "start": begin, "end": end,
                       "all_day": bool(all_day), "calendar": cal, "ticket": key.group(1) if key else "",
                       "uid": uid or "", "google": bool(gcal_id(ext)), "gcal": gcal_id(ext),
                       "color": (color or "")[:7]})  # calendar colour: events on "default colour" use it
    return {"events": events, "synced": local_iso(synced) if synced else None}


# ---------- google calendar (recolour only) ----------

_google = {"state": None, "access": None, "expires": 0}


def google_start_key(start):
    """Google's start {dateTime|date} in the same form calendar() uses for "start"."""
    if "dateTime" in start:
        return datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00")).astimezone().isoformat(timespec="minutes")
    return start.get("date", "")


def google_access():
    client, token = keychain("work-cockpit-google"), keychain("work-cockpit-google-token")
    if not client or not token:
        return None
    if _google["access"] and time.time() < _google["expires"] - 60:
        return _google["access"]
    r = http_json("https://oauth2.googleapis.com/token", urllib.parse.urlencode({
        "client_id": client[0], "client_secret": client[1], "refresh_token": token[1], "grant_type": "refresh_token"}).encode())
    _google.update(access=r["access_token"], expires=time.time() + r.get("expires_in", 3600))
    return _google["access"]


def google_call(path, body=None, method=None, **query):
    url = "https://www.googleapis.com/calendar/v3" + path + ("?" + urllib.parse.urlencode(query) if query else "")
    headers = {"Authorization": "Bearer " + google_access(), "Content-Type": "application/json"}
    return http_json(url, body, headers, method)


def google_auth_url():
    client = keychain("work-cockpit-google")
    if not client:
        return None
    _google["state"] = secrets.token_urlsafe(24)
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": client[0], "redirect_uri": REDIRECT, "response_type": "code", "scope": GOOGLE_SCOPE,
        "access_type": "offline", "prompt": "consent", "state": _google["state"]})


def google_finish(query):
    q = urllib.parse.parse_qs(query)
    if not _google["state"] or q.get("state", [""])[0] != _google["state"]:
        return "That sign-in link is stale. Start again from the cockpit."
    _google["state"] = None
    client = keychain("work-cockpit-google")
    r = http_json("https://oauth2.googleapis.com/token", urllib.parse.urlencode({
        "code": q.get("code", [""])[0], "client_id": client[0], "client_secret": client[1],
        "redirect_uri": REDIRECT, "grant_type": "authorization_code"}).encode())
    if not r.get("refresh_token"):
        return "Google didn't return a refresh token. Remove the cockpit's access in your Google account and try again."
    ok, out = run_full(["security", "add-generic-password", "-U", "-s", "work-cockpit-google-token", "-a", "cockpit", "-w", r["refresh_token"]])
    return None if ok else "Couldn't save the token to Keychain: " + out


def gcolors():
    if not keychain("work-cockpit-google"):
        return {"setup": True, "client": False}
    if not keychain("work-cockpit-google-token"):
        return {"setup": True, "client": True}
    today = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    google_access()  # refresh the token once, before the parallel calls

    def one(cid):
        try:
            return google_call(f"/calendars/{urllib.parse.quote(cid)}/events", singleEvents="true", maxResults=2500,
                               timeMin=(today - timedelta(days=4)).isoformat(), timeMax=(today + timedelta(days=8)).isoformat(),
                               fields="items(iCalUID,colorId,start)").get("items", [])
        except urllib.error.HTTPError:
            return []  # a calendar this account can't read

    cals = {e["gcal"] for e in calendar()["events"]} - {""}  # only calendars that have events on the page
    colors = {}
    with ThreadPoolExecutor(4) as ex:
        for items in ex.map(one, cals):
            for it in items:
                if it.get("colorId"):
                    colors[f"{it['iCalUID']}|{google_start_key(it['start'])}"] = it["colorId"]
    return {"colors": colors, "names": GCOLORS}


def db_rows(q, *params):
    with ro(CALENDAR_DB) as db:
        return db.execute(q, params).fetchall()


def act_recolor(uid, start, color):
    if color not in GCOLORS or not uid or not start:
        return False, "Not allowed."
    if not google_access():
        return False, "Google isn't connected yet."
    row = db_rows("SELECT c.external_id FROM CalendarItem i JOIN Calendar c ON c.ROWID = i.calendar_id WHERE i.unique_identifier = ? LIMIT 1", uid)
    cid = gcal_id(row[0][0]) if row else ""
    if not cid:
        return False, "That event isn't on a Google calendar."
    base = f"/calendars/{urllib.parse.quote(cid)}/events"
    try:
        items = google_call(base, iCalUID=uid, fields="items(id,recurrence)").get("items", [])
        if not items:
            return False, "Google doesn't know that event."
        eid = items[0]["id"]
        if items[0].get("recurrence"):  # recolour just this occurrence
            t = datetime.fromisoformat(start if "T" in start else start + "T00:00").astimezone()
            inst = google_call(f"{base}/{eid}/instances", timeMin=(t - timedelta(minutes=1)).isoformat(),
                               timeMax=(t + timedelta(minutes=1)).isoformat(), fields="items(id)").get("items", [])
            if not inst:
                return False, "Couldn't find that occurrence on Google."
            eid = inst[0]["id"]
        google_call(f"{base}/{eid}", {"colorId": color}, method="PATCH")
    except urllib.error.HTTPError as e:
        return False, f"Google answered {e.code} {e.reason}."
    _cache.pop("gcolors", None)
    return True, f"Coloured {GCOLORS[color]}."


# ---------- mail ----------

def mail_db():
    dbs = sorted(HOME.glob("Library/Mail/V*/MailData/Envelope Index"))
    return dbs[-1] if dbs else None


def box_path(url):
    """'imap://ACCOUNT/%5BGmail%5D/All%20Mail' -> '[Gmail]/All Mail'."""
    return urllib.parse.unquote(url.split("/", 3)[3]) if url.count("/") >= 3 else ""


def mail_scopes(db):
    """{label: (sql condition on messages m, params, gmail search prefix)}, plus the Gmail account and All Mail box."""
    boxes = dict(db.execute("SELECT ROWID, url FROM mailboxes"))
    allmail = next((rid for rid, u in boxes.items() if box_path(u) == "[Gmail]/All Mail"), None)
    scopes = {}
    for label in MAIL_LABELS:
        ids = [rid for rid, u in boxes.items() if box_path(u).rsplit("/", 1)[-1] == label]
        if ids:
            scopes[label] = (f"m.ROWID IN (SELECT message_id FROM labels WHERE mailbox_id IN ({','.join('?' * len(ids))}))",
                             ids, f'label:{label.replace(" ", "-").lower()} ')
    acct = None
    if allmail:
        acct = boxes[allmail].split("/")[2]
        excl = [rid for rid, u in boxes.items() if u.split("/")[2] == acct and box_path(u) not in INBOXISH]
        scopes["General"] = (f"m.mailbox = ? AND NOT EXISTS (SELECT 1 FROM labels l WHERE l.message_id = m.ROWID "
                             f"AND l.mailbox_id IN ({','.join('?' * len(excl))}))", [allmail, *excl], "has:nouserlabels ")
    return scopes, acct


def mail(limit=10):
    path = mail_db()
    if not path:
        return {"error": "Apple Mail has no mailbox on this Mac."}
    out = []
    with ro(path) as db:
        scopes, _ = mail_scopes(db)
        for label in [*MAIL_LABELS, "General"]:
            if label not in scopes:
                out.append({"label": label, "unread": 0, "messages": [], "missing": True})
                continue
            where, params, search = scopes[label]
            unread = db.execute(f"SELECT count(*) FROM messages m WHERE m.deleted = 0 AND m.read = 0 AND {where}", params).fetchone()[0]
            # labels list unread mail; General lists the latest mail, read or not (it rarely has unread)
            unread_only = "" if label == "General" else "AND m.read = 0"
            rows = db.execute(f"""SELECT m.ROWID, m.date_received, s.subject, a.address, a.comment, m.read
                                    FROM messages m JOIN subjects s ON s.ROWID = m.subject LEFT JOIN addresses a ON a.ROWID = m.sender
                                   WHERE m.deleted = 0 {unread_only} AND {where}
                                   ORDER BY m.date_received DESC LIMIT ?""", (*params, limit)).fetchall()
            msgs = [{"id": rid, "read": bool(read), "date": datetime.fromtimestamp(received).astimezone().isoformat(timespec="minutes"),
                     "subject": subject or "(no subject)", "from": name or (address or "").split("@")[0],
                     "ticket": (KEY.search(subject or "") or [None, ""])[1],
                     "link": "https://mail.google.com/mail/u/0/#search/" + urllib.parse.quote(
                         search + f'subject:"{(subject or "").replace(chr(34), "")[:80]}"')}
                    for rid, received, subject, address, name, read in rows]
            out.append({"label": label, "unread": unread, "messages": msgs})
    return {"labels": out}


MARK_READ = [  # argv: account id, mailbox name, message ids (Mail's AppleScript id == Envelope Index ROWID)
    "on run argv",
    "set wanted to {}",
    "repeat with i from 3 to count of argv",
    "set end of wanted to (item i of argv) as integer",
    "end repeat",
    "set n to 0",
    'tell application "Mail"',
    "set mb to mailbox (item 2 of argv) of (first account whose id is (item 1 of argv))",
    "repeat with m in (messages of mb whose read status is false)",
    "if wanted contains (id of m) then",
    "set read status of m to true",
    "set n to n + 1",
    "end if",
    "end repeat",
    "end tell",
    "return n",
    "end run",
]


def act_mail_read(ids=None, label=None):
    path = mail_db()
    if not path:
        return False, "No Apple Mail database."
    with ro(path) as db:
        scopes, acct = mail_scopes(db)
        if label:
            if label not in scopes:
                return False, "Unknown label."
            where, params, _ = scopes[label]
            ids = [r for (r,) in db.execute(f"SELECT m.ROWID FROM messages m WHERE m.deleted = 0 AND m.read = 0 AND {where}", params)]
    ids = [int(i) for i in ids or [] if str(i).isdigit()]
    if not ids:
        return True, "Nothing unread."
    if not acct:
        return False, "No Gmail account in Apple Mail."
    ok, out = osascript(MARK_READ, acct, "[Gmail]/All Mail", *ids)
    if not ok:
        return False, "Mail said: " + out[-300:] + (" (allow the cockpit to control Mail in System Settings › Privacy & Security › Automation)" if "-1743" in out else "")
    n = int(out) if out.isdigit() else 0
    return True, f"Marked {n} mail{'s' * (n != 1)} read."


# ---------- jira ----------

def jira_creds():
    return keychain("work-cockpit-jira")


def jira_call(creds, path, body=None):
    auth = base64.b64encode(f"{creds[0]}:{creds[1]}".encode()).decode()
    return http_json(JIRA_SITE + path, body, {"Authorization": "Basic " + auth, "Accept": "application/json",
                                             "Content-Type": "application/json"})


def jira():
    creds = jira_creds()
    if not creds:
        return {"setup": True}
    try:
        issues, token = [], None
        for _ in range(3):  # up to 300 tickets
            q = {"jql": JIRA_TODO, "fields": "summary,status,updated,issuetype,priority", "maxResults": 100}
            if token:
                q["nextPageToken"] = token
            r = jira_call(creds, "/rest/api/3/search/jql?" + urllib.parse.urlencode(q))
            issues += r.get("issues", [])
            token = r.get("nextPageToken")
            if r.get("isLast", True) or not token:
                break
        if not issues:  # bad credentials still get 200 + nothing (anonymous), so make sure we are someone
            jira_call(creds, "/rest/api/3/myself")
        waiting = jira_call(creds, "/rest/api/3/search/approximate-count", {"jql": JIRA_REVIEW}).get("count")
    except urllib.error.HTTPError as e:
        return {"error": f"Jira refused the login ({e.code}). Store your real Atlassian email and API token: "
                         "security add-generic-password -U -s work-cockpit-jira -a YOUR_EMAIL -w YOUR_TOKEN"}
    except (urllib.error.URLError, TimeoutError) as e:
        return {"error": f"Couldn't reach Jira: {e}"}
    tickets = [{"key": i["key"], "summary": f["summary"], "status": f["status"]["name"], "updated": f.get("updated", ""),
                "type": (f.get("issuetype") or {}).get("name", ""), "priority": (f.get("priority") or {}).get("name", "")}
               for i in issues for f in [i["fields"]]]
    return {"tickets": tickets, "waiting": waiting, "site": JIRA_SITE}


def jira_move(key, to):
    """Move a ticket through the transition whose name or target status matches `to`."""
    creds = jira_creds()
    if not creds:
        return False, "Jira isn't connected yet (no token in Keychain)."
    try:
        options = jira_call(creds, f"/rest/api/3/issue/{key}/transitions").get("transitions", [])
        pick = next((t for t in options if to.lower() in (t["name"].lower(), t["to"]["name"].lower())), None)
        if not pick:
            names = ", ".join(t["to"]["name"] for t in options) or "none"
            return False, f"{key} can't move to {to} from here. Allowed: {names}."
        jira_call(creds, f"/rest/api/3/issue/{key}/transitions", {"transition": {"id": pick["id"]}})
    except urllib.error.HTTPError as e:
        return False, f"Jira answered {e.code} {e.reason}."
    _cache.pop("jira", None)
    return True, f"{key} moved to {pick['to']['name']}."


# ---------- code (work repos only) ----------

def work_groups():
    return cached("groups", 300, scan_groups)  # folders rarely change; actions reset it


def scan_groups():
    """Checkouts of WORK_REPOS, grouped by repository: [[main, worktree, ...], ...]."""
    seen = {}
    for root in REPO_ROOTS:
        if not root.is_dir():
            continue
        for d in sorted(root.iterdir()):
            if d.name.startswith(".") or not (d / ".git").exists():
                continue
            remote = (git(d, "remote", "get-url", "origin") or "").lower()
            if not any(r.lower() in remote for r in WORK_REPOS):
                continue
            common = git(d, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if common:
                seen.setdefault(common, []).append(d)
    return list(seen.values())


def https_url(remote):
    if not remote:
        return ""
    if remote.startswith("git@github.com:"):
        remote = "https://github.com/" + remote.split(":", 1)[1]
    return remote[:-4] if remote.endswith(".git") else remote


def repo_state(paths):
    main = paths[0]
    default = BASE_BRANCH if git(main, "rev-parse", "--verify", "-q", f"origin/{BASE_BRANCH}") else \
        (git(main, "symbolic-ref", "--short", "refs/remotes/origin/HEAD") or "origin/main").removeprefix("origin/")
    base = f"origin/{default}"

    worktrees, cur = [], {}
    for line in (git(main, "worktree", "list", "--porcelain") or "").splitlines() + [""]:
        if line.startswith("worktree "):
            cur = {"path": line[9:]}
        elif line.startswith("branch "):
            cur["branch"] = line[7:].removeprefix("refs/heads/")
        elif not line and cur:
            worktrees.append(cur)
            cur = {}

    merged = set((git(main, "branch", "--merged", base, "--format=%(refname:short)") or "").split())
    unpushed, gone, local = [], [], []
    for r in (git(main, "for-each-ref", "--format=%(refname:short)|%(upstream:short)|%(upstream:track)", "refs/heads") or "").splitlines():
        name, up, track = (r.split("|") + ["", ""])[:3]
        local.append(name)
        if "[gone]" in track:
            gone.append(name)
        elif name not in merged and (not up or "ahead" in track):
            unpushed.append(name)

    checkouts = []
    for w in worktrees:
        # only count it as pushed when it tracks origin/<same name>, not e.g. origin/dev
        pushed = git(w["path"], "rev-parse", "--abbrev-ref", "@{u}") == f"origin/{w.get('branch')}"
        ab = pushed and git(w["path"], "rev-list", "--left-right", "--count", "@{u}...HEAD")
        behind, ahead = (int(x) for x in ab.split()) if ab else (0, 0)
        checkouts.append({"path": w["path"].replace(str(HOME), "~"), "branch": w.get("branch", "(detached)"),
                          "dirty": len((git(w["path"], "status", "--porcelain") or "").splitlines()),
                          "ahead": ahead, "behind": behind, "upstream": bool(ab),
                          "own": int(git(w["path"], "rev-list", "--count", f"{base}..HEAD") or 0),
                          # a fresh, never-pushed branch sits inside dev too; that isn't "merged"
                          "merged": bool(ab) and w.get("branch") in merged and w.get("branch") != default})
    url = https_url(git(main, "remote", "get-url", "origin"))
    return {"repo": url.removeprefix("https://github.com/") or main.name, "url": url,
            "path": str(main).replace(str(HOME), "~"), "default": default,
            "last_commit": git(main, "log", "-1", "--format=%cs") or "", "checkouts": checkouts,
            "merged_branches": sorted(merged - {default, "main", "master"} - {w.get("branch") for w in worktrees}),
            "unpushed": unpushed, "gone": gone, "branches": local}


def suggest(s):
    """Turn a repo state into (level, [(text, action)]). Pure, so --check can test it."""
    todo = []
    for c in s["checkouts"]:
        if c["dirty"]:
            todo.append((f"{c['dirty']} uncommitted change{'s' * (c['dirty'] != 1)} on {c['branch']}", None))
        if c["branch"] == s["default"] and c["behind"]:
            todo.append((f"{c['path']} is {c['behind']} commit{'s' * (c['behind'] != 1)} behind {s['default']}",
                         {"name": "pull", "path": c["path"], "label": "Pull"}))
        if c["ahead"]:
            todo.append((f"{c['branch']} has {c['ahead']} commit{'s' * (c['ahead'] != 1)} not pushed", None))
    if s["checkouts"] and s["checkouts"][0]["merged"]:
        todo.append((f"{s['checkouts'][0]['branch']} is merged. Start your next ticket", None))
    if s["unpushed"]:
        n = len(s["unpushed"])
        todo.append((f"{n} branch{'es' * (n != 1)} never pushed: " + ", ".join(s["unpushed"][:3]) + (f" +{n - 3}" if n > 3 else ""), None))
    if len(s["merged_branches"]) >= 3:
        todo.append((f"{len(s['merged_branches'])} local branches already merged into {s['default']}",
                     {"name": "prune", "path": s["path"], "label": "Delete them", "confirm": True}))
    if todo:
        return "act", todo
    return "ok", [("All clean", None)]


def code():
    with ThreadPoolExecutor(4) as ex:
        states = list(ex.map(repo_state, work_groups()))
    for s in states:
        level, todo = suggest(s)
        s.update(level=level, todo=[{"text": t, "action": a} for t, a in todo])
    return {"repos": states}


# ---------- pull requests (work repos only) ----------

PR_FIELDS = "number,title,url,state,isDraft,headRefName,reviewDecision,statusCheckRollup,updatedAt,mergedAt,labels"


def checks(roll):
    states = [(c.get("conclusion") or c.get("state") or c.get("status") or "").upper() for c in roll or []]
    if any(s in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE") for s in states):
        return "fail"
    if any(s in ("PENDING", "IN_PROGRESS", "QUEUED", "EXPECTED", "WAITING", "REQUESTED", "") for s in states):
        return "pending"
    return "pass" if states else "none"


def gh_list(repo, *args):
    raw = run(["gh", "pr", "list", "-R", repo, *args, "--json", PR_FIELDS], timeout=30)
    if raw is None:
        return None
    rows = json.loads(raw)
    for p in rows:
        p["checks"] = checks(p.pop("statusCheckRollup", None))
        p["labels"] = [l["name"] for l in p.get("labels") or []]
        p["repo"] = repo
    return rows


def prs():
    jobs = [(r, a) for r in WORK_REPOS for a in (("--author", "@me", "--state", "all", "--limit", "25"),
                                                  ("--search", "review-requested:@me", "--state", "open", "--limit", "20"))]
    with ThreadPoolExecutor(4) as ex:
        res = list(ex.map(lambda j: gh_list(j[0], *j[1]), jobs))
    if any(r is None for r in res):
        return {"error": "gh failed. Run `gh auth status` in a terminal."}
    mine = [p for i in range(0, len(res), 2) for p in res[i]]
    review = [p for i in range(1, len(res), 2) for p in res[i]]
    return {"mine": mine, "review": review}


def pr_changes(old, new):
    """[(title, text)] worth a Mac notification when PR data goes from `old` to `new`. Pure."""
    out, before = [], {p["number"]: p for p in old.get("mine", [])}
    for p in new.get("mine", []):
        o, tag = before.get(p["number"]), f"#{p['number']} {p['title']}"
        if not o:
            continue
        if p["state"] == "MERGED" and o["state"] != "MERGED":
            out.append(("PR merged", tag))
        if p["reviewDecision"] != o["reviewDecision"] and p["reviewDecision"] in ("CHANGES_REQUESTED", "APPROVED"):
            out.append(("Changes requested" if p["reviewDecision"] == "CHANGES_REQUESTED" else "PR approved", tag))
        if p["checks"] == "fail" and o["checks"] != "fail":
            out.append(("CI failed", tag))
        if CHANGES_LABEL in p["labels"] and CHANGES_LABEL not in o["labels"]:
            out.append(("Marked changes-requested", tag))
    seen = {p["number"] for p in old.get("review", [])}
    out += [("Review requested", f"#{p['number']} {p['title']}") for p in new.get("review", []) if p["number"] not in seen]
    return out


def notifier():
    """Ping 2 minutes before each calendar block, and when your PRs change."""
    pinged, last = set(), None
    while True:
        try:
            now = datetime.now().astimezone()
            for e in calendar(back=0, ahead=1)["events"]:
                if e["all_day"] or e["id"] in pinged:
                    continue
                if timedelta(0) < datetime.fromisoformat(e["start"]) - now <= timedelta(minutes=2):
                    pinged.add(e["id"])
                    notify(f"At {e['start'][11:16]}", e["title"])
            cur = cached("prs", 60, prs)
            if "error" not in cur:
                if last is not None:
                    for title, text in pr_changes(last, cur):
                        notify(title, text)
                last = cur
        except Exception as e:  # never let the notifier die
            print("notifier:", e, file=sys.stderr)
        time.sleep(60)


# ---------- actions ----------

def work_paths():
    return {os.path.expanduser(c["path"]): c for s in cached("code", 10, code)["repos"] for c in s["checkouts"]}


def main_checkout():
    groups = work_groups()
    return str(groups[0][0]) if groups else None


def act_switch(key):
    """Switch the main work checkout to the ticket's existing local branch (never creates one)."""
    if not KEY_FULL.match(key or ""):
        return False, "That isn't a ticket key."
    co = main_checkout()
    if not co:
        return False, "No work checkout found."
    if git(co, "status", "--porcelain"):
        return False, f"{co.replace(str(HOME), '~')} has uncommitted changes. Commit or stash them, then try again."
    found = (git(co, "for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", f"refs/heads/{key}-*", f"refs/heads/{key}") or "").splitlines()
    if not found:
        return False, f"There's no local branch for {key}."
    if (git(co, "branch", "--show-current") or "") == found[0]:
        return True, f"Already on {found[0]}."
    ok, out = run_full(["git", "-C", co, "switch", found[0]])
    if not ok:
        return False, out
    msg = f"Switched to {found[0]}."
    if jira_creds():
        moved, jmsg = jira_move(key, "In Progress")
        msg += " " + (jmsg if moved else "Jira left as is: " + jmsg)
    return True, msg


def act_prune(path):
    p = os.path.expanduser(path)
    groups = {str(g[0]): g for g in work_groups()}
    if p not in groups:
        return False, "Not a work repo."
    run_full(["git", "-C", p, "fetch", "--prune", "origin"])
    s = repo_state(groups[p])
    names = s["merged_branches"]
    if not names:
        return True, "Nothing to delete."
    ok, out = run_full(["git", "-C", p, "branch", "-d", *names], timeout=120)
    deleted = out.count("Deleted branch")
    return ok, f"Deleted {deleted} merged branch{'es' * (deleted != 1)}." + ("" if ok else " Some were refused: " + out[-300:])


def act_pull(path):
    p = os.path.expanduser(path)
    c = work_paths().get(p)
    if not c:
        return False, "Not a work checkout."
    if c["dirty"]:
        return False, "That checkout has uncommitted changes."
    ok, out = run_full(["git", "-C", p, "pull", "--ff-only"])
    return ok, ("Pulled " + c["branch"] + ".") if ok else out[-300:]


def act_open(app, path):
    p = os.path.expanduser(path)
    if p not in work_paths():
        return False, "Not a work checkout."
    if app == "zed":
        ok, out = run_full(["zed", p])
    elif app == "ghostty":
        ok, out = ghostty(p, "nvim", ".")
    else:
        return False, "Unknown app."
    return ok, {"zed": "Opened in Zed.", "ghostty": "Opened nvim in Ghostty."}[app] if ok else out


def act_claude_ticket(key):
    if not KEY_FULL.match(key or ""):
        return False, "That isn't a ticket key."
    co = main_checkout()
    if not co:
        return False, "No work checkout found."
    ok, out = ghostty(co, claude_bin(), CLAUDE_TICKET.format(key=key))
    return ok, f"Claude is working {key} in Ghostty." if ok else out


def act_resolve(number, path):
    """Put the chosen worktree on the PR's branch and run the resolve prompt (e.g. /resolve-pr-reviews) there."""
    p, wp = os.path.expanduser(path or ""), work_paths()
    c = wp.get(p)
    if not c:
        return False, "Not a work checkout."
    pr = next((x for x in cached("prs", 60, prs).get("mine", []) if x["number"] == number and x["state"] == "OPEN"), None)
    if not pr:
        return False, f"#{number} isn't one of your open PRs."
    br = pr["headRefName"]
    if c["branch"] != br:
        other = next((k for k, v in wp.items() if v["branch"] == br), None)
        if other:
            return False, f"{br} is already checked out in {other.replace(str(HOME), '~')}. Pick that one."
        if c["dirty"]:
            return False, "That worktree has uncommitted changes."
        run_full(["git", "-C", p, "fetch", "origin", br])
        ok, out = run_full(["git", "-C", p, "switch", br])  # the PR's own branch, local or from origin
        if not ok:
            return False, out[-300:]
    ok, out = ghostty(p, claude_bin(), CLAUDE_RESOLVE)
    return ok, f"Claude is resolving #{number} in {path}." if ok else out


def act_jira(key, to):
    if not KEY_FULL.match(key or "") or to not in ("In Progress", "Ready for Review"):
        return False, "Not allowed."
    return jira_move(key, to)


ACTIONS = {  # the only things the page can make this Mac do
    "switch": lambda a: act_switch(a.get("key")),
    "jira": lambda a: act_jira(a.get("key"), a.get("to")),
    "prune": lambda a: act_prune(a.get("path", "")),
    "pull": lambda a: act_pull(a.get("path", "")),
    "open": lambda a: act_open(a.get("app"), a.get("path", "")),
    "claude_ticket": lambda a: act_claude_ticket(a.get("key")),
    "resolve": lambda a: act_resolve(int(a.get("number") or 0), a.get("path", "")),
    "mail_read": lambda a: act_mail_read(a.get("ids"), a.get("label")),
    "recolor": lambda a: act_recolor(a.get("uid", ""), a.get("start", ""), str(a.get("color", ""))),
}


# ---------- server ----------

def page_config():
    repo = WORK_REPOS[0] if WORK_REPOS else ""
    return {"repo": repo, "repo_name": repo.split("/")[-1] or "Code", "repo_url": f"https://github.com/{repo}" if repo else "",
            "jira_site": JIRA_SITE, "labels": C["mail_labels"], "workday": C.get("workday", ["08:00", "17:30"]),
            "ticket_prompt": CLAUDE_TICKET, "configured": CONFIG_FILE.exists()}


ROUTES = {
    "/api/config": page_config,
    "/api/calendar": lambda: calendar(),
    "/api/mail": lambda: mail(),
    "/api/jira": lambda: cached("jira", 120, jira),
    "/api/code": lambda: cached("code", 10, code),
    "/api/prs": lambda: cached("prs", 60, prs),
    "/api/gcolors": lambda: cached("gcolors", 60, gcolors),
}
DISK_HINT = ("macOS blocked the read. Give python3 Full Disk Access in "
             "System Settings › Privacy & Security, then restart the cockpit.")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get("Host") not in HOSTS:  # blocks DNS-rebinding pages
            return self.send_error(403)
        path, _, query = self.path.partition("?")
        if path == "/":
            self.reply(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/oauth/google/start":
            url = google_auth_url()
            self.redirect(url or BASE_URL + "/")
        elif path == "/oauth/google":
            try:
                err = google_finish(query)
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
            if err:
                self.reply(400, f"<p>{err}</p><p><a href='{BASE_URL}/'>Back to the cockpit</a></p>".encode(), "text/html; charset=utf-8")
            else:
                _cache.pop("gcolors", None)
                self.redirect(BASE_URL + "/")
        elif path in ROUTES:
            if "fresh=1" in query:  # the page asks for this after you come back to the tab
                _cache.pop(path.rsplit("/", 1)[-1], None)
            try:
                data = ROUTES[path]()
            except sqlite3.Error as e:
                data = {"error": DISK_HINT if "unable to open" in str(e) or "authoriz" in str(e) else f"Database error: {e}"}
            except Exception as e:  # keep one broken source from taking the page down
                data = {"error": f"{type(e).__name__}: {e}"}
            self.reply(200, json.dumps(data).encode(), "application/json")
        else:
            self.send_error(404)

    def do_POST(self):
        # Only this page may trigger actions: right host + same origin + JSON body (blocks other websites).
        if self.path != "/api/action" or self.headers.get("Host") not in HOSTS or self.headers.get("Origin") not in ORIGINS \
                or not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self.send_error(403)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            fn = ACTIONS.get(body.get("name"))
            ok, msg = fn(body) if fn else (False, "Unknown action.")
            for k in ("code", "groups"):  # git state may have changed
                _cache.pop(k, None)
        except Exception as e:
            ok, msg = False, f"{type(e).__name__}: {e}"
        self.reply(200, json.dumps({"ok": ok, "message": msg}).encode(), "application/json")

    def redirect(self, url):
        self.send_response(302)
        self.send_header("Location", url)
        self.end_headers()

    def reply(self, code, body, kind):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def verify_request(self, request, client_address):
        return is_loopback(client_address[0])  # nobody on the network gets an answer


def is_loopback(ip):
    return ip.startswith("127.") or ip in ("::1", "::ffff:127.0.0.1")


def check():
    base = {"path": "~/r", "default": "dev", "last_commit": time.strftime("%Y-%m-%d"),
            "merged_branches": [], "unpushed": [], "gone": []}
    co = {"path": "~/r", "branch": "dev", "dirty": 0, "merged": False, "ahead": 0, "behind": 0, "upstream": True}
    assert suggest({**base, "checkouts": [co]})[0] == "ok"
    busy = {**base, "unpushed": ["fix-a"], "merged_branches": ["a", "b", "c"],
            "checkouts": [{**co, "branch": "feat", "dirty": 2, "merged": True}, {**co, "path": "~/r/wt", "behind": 3}]}
    level, todo = suggest(busy)
    texts = " | ".join(t for t, _ in todo)
    assert level == "act", todo
    for want in ("2 uncommitted", "3 commits behind", "never pushed: fix-a", "3 local branches", "feat is merged"):
        assert want in texts, (want, texts)
    names = [a["name"] for _, a in todo if a]
    assert names == ["pull", "prune"], names
    assert checks([{"conclusion": "SUCCESS"}, {"status": "IN_PROGRESS", "conclusion": ""}]) == "pending"
    assert checks([{"conclusion": "FAILURE"}]) == "fail" and checks([{"state": "SUCCESS"}]) == "pass" and checks([]) == "none"
    assert https_url("git@github.com:o/r.git") == "https://github.com/o/r"
    assert KEY.match("BB-307 – finalize").group(1) == "BB-307" and not KEY.match("Lunch Break")
    # PR notifications
    pr = {"number": 7, "title": "T", "state": "OPEN", "reviewDecision": "REVIEW_REQUIRED", "checks": "pending", "labels": []}
    later = {**pr, "reviewDecision": "CHANGES_REQUESTED", "checks": "fail", "labels": [CHANGES_LABEL]}
    got = [t for t, _ in pr_changes({"mine": [pr], "review": []}, {"mine": [later], "review": [{**pr, "number": 9}]})]
    assert got == ["Changes requested", "CI failed", "Marked changes-requested", "Review requested"], got
    assert pr_changes({"mine": [pr]}, {"mine": [pr]}) == [] and pr_changes({"mine": []}, {"mine": [later]}) == []
    # mail + calendar plumbing
    assert box_path("imap://A/%5BGmail%5D/All%20Mail") == "[Gmail]/All Mail" and box_path("imap://A/Work%20Stuff") == "Work Stuff"
    assert box_path("imap://A/%5BGmail%5D/Sent%20Mail") not in INBOXISH and box_path("imap://A/INBOX") in INBOXISH
    assert gcal_id("/calendar/dav/me%40example.com/events/") == "me@example.com" and gcal_id("") == ""
    t = datetime(2026, 12, 4, 9, 15).astimezone()
    assert google_start_key({"dateTime": t.isoformat()}) == t.isoformat(timespec="minutes")
    assert google_start_key({"date": "2026-12-05"}) == "2026-12-05" and len(GCOLORS) == 11
    assert is_loopback("127.0.0.1") and not is_loopback("192.168.1.20") and not is_loopback("10.0.0.127")
    print("check ok")


if __name__ == "__main__":
    if "--check" in sys.argv:
        check()
    else:
        # macOS only lets a normal user take port 80 on 0.0.0.0; LocalServer drops every non-loopback client
        tries = [("127.0.0.1", PORTS[0])] + ([("0.0.0.0", PORTS[0])] if PORTS[0] < 1024 else []) + [("127.0.0.1", PORTS[1])]
        for addr, port in tries:
            try:
                server = LocalServer((addr, port), Handler)
                break
            except OSError:
                continue
        else:
            sys.exit(f"Ports {PORTS[0]} and {PORTS[1]} are both taken.")
        set_port(port)
        print(f"Work cockpit on {BASE_URL}", flush=True)
        threading.Thread(target=notifier, daemon=True).start()
        if "--open" in sys.argv:
            subprocess.Popen(["open", BASE_URL])
        server.serve_forever()
