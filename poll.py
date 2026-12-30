#!/usr/bin/env python3
"""
Single-shot poller for the JI "What We're Watching" / Live Briefing page.

Two jobs, every run:

1. WWW watcher (unchanged): posts any newly added bullets to the main Slack
   webhook (SLACK_WEBHOOK_URL).

2. Live Briefing nudge: if the page has gone too long without a NEW entry, it
   nudges the #live-briefing channel (LIVE_BRIEFING_WEBHOOK) once every 8 hours
   of staleness — first at 8h, then 16h, 24h, ... — measured from the page's
   last-updated banner.

   As soon as a new entry appears, the clock resets to zero. Never posts on
   Saturday (America/New_York) — see SKIP_SATURDAY. If the page has been static
   longer than DORMANT_HOURS, it stops nudging until something new appears.

Auth: sends JI_COOKIE (a full subscriber Cookie header) so the page renders the
live subscriber list rather than the public morning-Kickoff snapshot. Also sends
X-JI-Watcher-Token (JI_BYPASS_TOKEN) if set, so JI's Cloudflare allowlists this
watcher past its bot block.

State (watcher_state.json, committed back to the repo after each run):
  { "seen": [bullet ids...], "last_new": <epoch when a new bullet last appeared>,
    "nudges": <how many nudges sent since that last new bullet> }
Legacy state files (a bare JSON array of ids) are migrated automatically.
"""

import difflib
import hashlib
import json
import os
import sys
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
import http.client
from urllib.error import HTTPError, URLError
from http.cookiejar import CookieJar
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, NavigableString, Tag

WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")
LIVE_BRIEFING_WEBHOOK = os.environ.get("LIVE_BRIEFING_WEBHOOK", "")
JI_COOKIE = os.environ.get("JI_COOKIE", "")
BYPASS_TOKEN = os.environ.get("JI_BYPASS_TOKEN", "")
JI_USERNAME = os.environ.get("JI_USERNAME", "")
JI_PASSWORD = os.environ.get("JI_PASSWORD", "")

PAGE_URL = "https://jewishinsider.com/what-we-are-watching/"
LOGIN_URL = "https://jewishinsider.com/wp-login.php"
STATE_FILE = Path(__file__).parent / "watcher_state.json"
REPO = STATE_FILE.parent
MIN_BULLET_LENGTH = 80
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
GIT_ID = [
    "-c", "user.name=github-actions[bot]",
    "-c", "user.email=github-actions[bot]@users.noreply.github.com",
]

# --- Live Briefing nudge config ---
CYCLE = [8]                # nudge every 8h of staleness (8h, 16h, 24h, ...)
DORMANT_HOURS = 72         # stop nudging if the page is static longer than this
SKIP_SATURDAY = True       # no nudges on Saturday (America/New_York)
TZ = ZoneInfo("America/New_York")
def nudge_text(elapsed_h):
    hrs = round(elapsed_h)
    unit = "hour" if hrs == 1 else "hours"
    return (
        "What's happening now that readers need to know? Make sure to put it up "
        f"on the Live Briefing — it's been about {hrs} {unit} since the last update."
    )


def cumulative_offset(n):
    """Hours of silence at which the n-th nudge (0-indexed) is due."""
    return sum(CYCLE[i % len(CYCLE)] for i in range(n + 1))


def slack_escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def node_to_slack(node):
    if isinstance(node, NavigableString):
        return slack_escape(str(node))
    if not isinstance(node, Tag):
        return ""
    inner = "".join(node_to_slack(c) for c in node.children)
    name = node.name.lower()
    if name in ("b", "strong"):
        stripped = inner.strip()
        return f" *{stripped}* " if stripped else ""
    if name in ("i", "em"):
        stripped = inner.strip()
        return f" _{stripped}_ " if stripped else ""
    if name == "a":
        href = node.get("href", "").strip()
        label = inner.strip() or href
        return f"<{href}|{label}>" if href else label
    if name == "br":
        return "\n"
    return inner


# Strings that show up when we get a Cloudflare challenge or a logged-out /
# paywalled page instead of the real subscriber list. If we see any of these
# (or simply zero bullets on a non-first run), the cookie is almost certainly
# expired and we must alert rather than silently watch the wrong content.
AUTH_WALL_MARKERS = (
    "just a moment",            # Cloudflare interstitial
    "cf-browser-verification",
    "attention required",
    "enable javascript and cookies",
    "subscribe to continue",
    "sign in to continue",
)
ALERT_THROTTLE_H = 6            # don't re-alert more than once per this many hours


def _fetch_html(cookie_header):
    """GET the WWW page with the given Cookie header. Retries transient
    JI-side blips (5xx, timeouts, connection drops) up to 3x. 4xx bubbles up."""
    headers = {"User-Agent": UA}
    if cookie_header:
        headers["Cookie"] = cookie_header
    if BYPASS_TOKEN:
        headers["X-JI-Watcher-Token"] = BYPASS_TOKEN
    last_err = None
    for attempt in range(3):
        try:
            with urlopen(Request(PAGE_URL, headers=headers), timeout=30) as r:
                return r.read().decode()
        except HTTPError as e:
            last_err = e
            if e.code < 500:
                raise
        except (URLError, TimeoutError, http.client.HTTPException, ConnectionError, OSError) as e:
            last_err = e
        if attempt < 2:
            time.sleep(3 + 2 * attempt)
    raise last_err


def _parse_bullets(html):
    soup = BeautifulSoup(html, "html.parser")
    bullets = []
    for li in soup.find_all("li", class_="ww-item"):
        if li.find(class_="wr_item_container"):
            continue  # skip Worthy Reads section
        plain = li.get_text(separator=" ", strip=True)
        if len(plain) < MIN_BULLET_LENGTH:
            continue
        formatted = node_to_slack(li)
        lines = [" ".join(line.split()) for line in formatted.split("\n")]
        formatted = "\n".join(l for l in lines if l)
        formatted = re.sub(r" +([,.;:!?)])", r"\1", formatted)
        formatted = re.sub(r"([(]) +", r"\1", formatted)
        bullets.append((plain, formatted))
    return bullets


def login():
    """POST credentials to wp-login.php; return a fresh Cookie header, or None
    if no credentials are configured or the login didn't produce a WP session
    cookie. Does NOT raise on failed login (so the caller can fall back to the
    stored JI_COOKIE and let the run fail naturally if that's also dead)."""
    if not JI_USERNAME or not JI_PASSWORD:
        return None
    cj = CookieJar()
    opener = build_opener(HTTPCookieProcessor(cj))
    opener.addheaders = [("User-Agent", UA), ("Referer", LOGIN_URL)]
    try:
        # Prime the test cookie WP checks on POST.
        opener.open(LOGIN_URL, timeout=30).read()
    except Exception as e:
        print(f"Login GET failed: {e}")
    data = urlencode({
        "log": JI_USERNAME,
        "pwd": JI_PASSWORD,
        "rememberme": "forever",
        "wp-submit": "Log In",
        "redirect_to": PAGE_URL,
        "testcookie": "1",
    }).encode()
    try:
        opener.open(LOGIN_URL, data=data, timeout=30).read()
    except Exception as e:
        print(f"Login POST failed: {e}")
        return None
    header = "; ".join(f"{c.name}={c.value}" for c in cj)
    if "wordpress_logged_in_" in header:
        print("Auto-login succeeded — got fresh WP session cookies.")
        return header
    print("Auto-login did not produce a wordpress_logged_in cookie (bad creds? "
          "Cloudflare? 2FA?).")
    return None


def fetch_bullets():
    """Fetch the page with the stored cookie. If it comes back as the
    logged-out/freeuser snapshot AND we have credentials, auto-login and retry
    once. Returns (bullets, html)."""
    cookie_header = JI_COOKIE
    html = _fetch_html(cookie_header)
    if "freeuser" in body_class(html) and JI_USERNAME and JI_PASSWORD:
        print("freeuser body class — stored cookie looks dead. Auto-logging in.")
        fresh = login()
        if fresh:
            html = _fetch_html(fresh)
    return _parse_bullets(html), html


SETTLE_SECONDS = 20        # gap between re-reads when the page has changed
SETTLE_TRIES = 4           # give up (and wait for the next run) after this many


def settled_fetch(bullets, html, prev_items):
    """If the page differs from the last run, re-read it until two reads in a
    row match, so we never report a page caught halfway through a save. Returns
    (bullets, html), or None if it is still changing."""
    def snap(bs):
        return [text_hash(formatted) for _, formatted in bs]
    if prev_items is not None and \
            {bullet_id(p): text_hash(p) for p, _ in bullets} == \
            {k: v.get("h") for k, v in prev_items.items()}:
        return bullets, html
    for _ in range(SETTLE_TRIES):
        time.sleep(SETTLE_SECONDS)
        again, html2 = fetch_bullets()
        if snap(again) == snap(bullets):
            return again, html2
        print("Page changed between reads (save in progress?) - re-reading.")
        bullets, html = again, html2
    return None


def bullet_id(text):
    normalized = " ".join(text.lower().split())[:80]
    return hashlib.md5(normalized.encode()).hexdigest()


def text_hash(text):
    """Hash of the bullet's FULL normalized text (bullet_id only covers the first
    80 chars, so it can't see edits further in)."""
    return hashlib.md5(" ".join(text.split()).encode()).hexdigest()


# --- Edit detection ---
# A bullet whose text changes after it was posted gets an "Updated" message, so
# fixes made after an item goes live reach the channel (and the WhatsApp agent
# that mirrors it). Edits past char 80 keep the same bullet_id and are caught by
# comparing full-text hashes. Edits inside the first 80 chars change the id; a
# "new" bullet that closely matches one that vanished in the same run is treated
# as an edit of it rather than reposted as new.
EDIT_MATCH_RATIO = 0.6     # similarity needed to call a new-id bullet an edit
MAX_EDITS_PER_RUN = 5      # more than this at once = page/template change; stay quiet


def similarity(a, b):
    return difflib.SequenceMatcher(None, a.split(), b.split()).ratio()


def describe_change(old, new, max_hunks=3):
    """Short Slack line listing what changed: ~old words~ → new words."""
    a, b = old.split(), new.split()
    parts = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b).get_opcodes():
        if op == "equal":
            continue
        was = slack_escape(" ".join(a[i1:i2]))
        now_ = slack_escape(" ".join(b[j1:j2]))
        if op == "replace":
            parts.append(f"~{was}~ → {now_}")
        elif op == "delete":
            parts.append(f"removed ~{was}~")
        else:
            parts.append(f"added \u201c{now_}\u201d")
    if not parts:
        return ""
    more = f" (+{len(parts) - max_hunks} more)" if len(parts) > max_hunks else ""
    return "; ".join(parts[:max_hunks]) + more


def _parse_state(text):
    """Return {'seen': set, 'last_new': float|None, 'nudges': int}. Migrates the
    legacy format (a bare JSON array of ids)."""
    try:
        data = json.loads(text)
    except Exception:
        return {"seen": set(), "last_new": None, "nudges": 0}
    if isinstance(data, list):  # legacy: just the seen ids
        return {"seen": set(data), "last_new": None, "nudges": 0,
                "alerted_at": None, "page_updated": None}
    return {
        "seen": set(data.get("seen", [])),
        "last_new": data.get("last_new"),
        "nudges": data.get("nudges", 0),
        "alerted_at": data.get("alerted_at"),
        "page_updated": data.get("page_updated"),
        "last_nudge_at": data.get("last_nudge_at"),
        "items": data.get("items"),
    }


def load_state():
    return _parse_state(STATE_FILE.read_text()) if STATE_FILE.exists() else \
        {"seen": set(), "last_new": None, "nudges": 0,
         "alerted_at": None, "page_updated": None}


def save_state(state):
    # Cap raised from 500 to 10000. The old 500 cap paired with lexical sort
    # dropped random on-page bullets from the seen set, causing them to
    # re-appear as "new" and re-post to Slack. 10000 gives ~10+ years of runway
    # given typical WWW additions per day, and the state file stays small.
    STATE_FILE.write_text(json.dumps({
        "seen": sorted(state["seen"])[-10000:],
        "last_new": state.get("last_new"),
        "nudges": state["nudges"],
        "alerted_at": state.get("alerted_at"),
        "page_updated": state.get("page_updated"),
        "last_nudge_at": state.get("last_nudge_at"),
        # Full text of the bullets currently on the page, keyed by bullet_id:
        # {"h": text_hash, "t": plain text}. Only on-page bullets are kept.
        "items": state.get("items"),
    }))


def git(*args):
    """Run a git command. A timeout or other subprocess error is NON-fatal:
    return a failed result so callers fall back (latest_state -> local state,
    record -> retry/skip) instead of crashing the whole run over a transient
    GitHub git hiccup."""
    try:
        return subprocess.run(
            ["git", "-C", str(REPO), *args],
            capture_output=True, text=True, timeout=60,
        )
    except subprocess.SubprocessError as e:
        print(f"git {' '.join(args)} did not complete ({e}) — treating as failed.")
        return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr=str(e))


def latest_state():
    """Freshest committed state from origin."""
    git("fetch", "-q", "origin", "main")
    r = git("show", "origin/main:watcher_state.json")
    return _parse_state(r.stdout) if r.returncode == 0 else load_state()


def record(state):
    """Push state; union the seen-set with origin's, keep our nudge metadata.
    Retries on a concurrent-push race."""
    for _ in range(5):
        git("fetch", "-q", "origin", "main")
        remote = git("show", "origin/main:watcher_state.json")
        rstate = _parse_state(remote.stdout) if remote.returncode == 0 else \
            {"seen": set()}
        merged = dict(state)
        merged["seen"] = set(state["seen"]) | rstate.get("seen", set())
        git("reset", "-q", "--hard", "origin/main")
        save_state(merged)
        git("add", "watcher_state.json")
        if git("diff", "--cached", "--quiet").returncode == 0:
            return
        git(*GIT_ID, "commit", "-q", "-m", "Update watcher state [skip ci]")
        if git("push", "-q", "origin", "HEAD:main").returncode == 0:
            return


def post_to_slack(webhook, text):
    body = json.dumps({"text": text, "username": "LB Watcher"}).encode()
    urlopen(
        Request(webhook, data=body, headers={"Content-Type": "application/json"}),
        timeout=15,
    ).read()


def body_class(html):
    """The <body> class attribute, lowercased ('' if not found). WordPress tags
    it 'freeuser' when NOT logged in as a subscriber; a valid cookie removes it."""
    m = re.search(r"<body[^>]*\bclass=[\"']([^\"']*)[\"']", html, re.IGNORECASE)
    return m.group(1).lower() if m else ""


def parse_page_updated(html):
    """Epoch (seconds) of the page's own '<div class="ww-updated"> Last updated
    <Month> <D>, <YYYY> - <H:MM> <AM/PM> ET' banner — the editors' own last-touch
    time, which is what the Live Briefing nudge measures staleness against.
    Returns None if the banner is missing or unparseable. Interpreted in ET."""
    soup = BeautifulSoup(html, "html.parser")
    el = soup.find(class_="ww-updated")
    text = el.get_text(" ", strip=True) if el else ""
    m = re.search(r"Last updated\s+(.+?)\s*ET\b", text, re.IGNORECASE)
    if not m:
        return None
    # e.g. "July 16, 2026 - 12:56 PM" -> "July 16 2026 12:56 PM"
    stamp = " ".join(m.group(1).replace("-", " ").replace(",", " ").split())
    for fmt in ("%B %d %Y %I:%M %p", "%b %d %Y %I:%M %p"):
        try:
            return datetime.strptime(stamp, fmt).replace(tzinfo=TZ).timestamp()
        except ValueError:
            continue
    return None


# Verified 2026-07-16 against a real authenticated Actions run: the subscriber
# page's <body> carries 'logged-in' and NOT 'freeuser'; the logged-out/expired-
# cookie page carries 'freeuser'. So blocking on 'freeuser' cannot false-positive
# on the working page.
BLOCK_ON_FREEUSER = True


def looks_like_auth_wall(html, bullets):
    """True if the fetched page is logged-out / challenged rather than the real
    subscriber list.

    Signals, safest first:
      - 'freeuser' body class = WordPress served the free/logged-out page. This is
        the definitive expired-cookie signal for this site (an expired cookie does
        NOT 403 — JI silently serves a different public snapshot). Gated behind
        BLOCK_ON_FREEUSER until verified against an authenticated run.
      - Cloudflare challenge / hard-block markers.
      - Zero bullets at all.
    """
    if BLOCK_ON_FREEUSER and "freeuser" in body_class(html):
        return True
    low = html.lower()
    if any(m in low for m in AUTH_WALL_MARKERS):
        return True
    return len(bullets) == 0


def alert_auth_failure(state, now):
    """Silently log an auth-wall detection. Slack posting was removed 2026-11-06
    once auto-login landed: fetch_bullets self-heals a dead cookie via
    login(), so a sustained freeuser state means login itself is failing
    (bad creds / Cloudflare / 2FA) and will surface as the existing
    3-consecutive-failures alert in the workflow — no need for a separate
    chatty one."""
    last = state.get("alerted_at")
    if last is not None and (now - last) < ALERT_THROTTLE_H * 3600:
        print(f"Auth wall, suppressed-last-logged {round((now-last)/3600,1)}h ago.")
        return
    print("Auth wall detected after auto-login attempt — fetch returned freeuser. "
          "Not posting to Slack (self-heal already tried).")
    state["alerted_at"] = now
    save_state(state)
    record(state)


def maybe_nudge(state, now, page_updated_ts):
    """Post the Live Briefing nudge if one is due, measuring staleness against the
    page's OWN 'Last updated' time (page_updated_ts) — not our hash-based bullet
    detection, which a mid-bullet edit would falsely trip. The nudge count resets
    only when that timestamp actually advances. Mutates and returns state."""
    if not LIVE_BRIEFING_WEBHOOK:
        print("LIVE_BRIEFING_WEBHOOK not set — skipping nudge check.")
        return state
    if page_updated_ts is None:
        print("No page 'Last updated' time — cannot measure staleness, skipping nudge.")
        return state

    # A genuinely newer page-update time = fresh content → restart the clock.
    if state.get("page_updated") != page_updated_ts:
        state["page_updated"] = page_updated_ts
        state["nudges"] = 0

    if SKIP_SATURDAY and datetime.fromtimestamp(now, TZ).weekday() == 5:
        print("It's Saturday (ET) — no nudge.")
        return state

    elapsed_h = (now - page_updated_ts) / 3600
    stamp = datetime.fromtimestamp(page_updated_ts, TZ).strftime("%-I:%M %p ET")
    if elapsed_h > DORMANT_HOURS:
        print(f"Page last updated {stamp}, {elapsed_h:.1f}h ago (> {DORMANT_HOURS}h) "
              f"— dormant, no nudge.")
        return state

    due_at = cumulative_offset(state["nudges"])
    print(f"Page last updated {stamp}, {elapsed_h:.2f}h ago; "
          f"{state['nudges']} nudge(s) sent; next due at {due_at}h.")
    if elapsed_h >= due_at:
        # Minimum-gap guard: never fire two nudges within min(CYCLE) hours of
        # each other, even if cumulative_offset says we're "overdue" (e.g. after
        # a cadence change or watcher downtime catching up on stale state).
        min_gap_s = min(CYCLE) * 3600
        last_nudge_at = state.get("last_nudge_at") or 0
        if now - last_nudge_at < min_gap_s:
            print(f"Last nudge was {(now - last_nudge_at)/3600:.2f}h ago; "
                  f"minimum gap is {min(CYCLE)}h — holding fire.")
            return state
        post_to_slack(LIVE_BRIEFING_WEBHOOK, nudge_text(elapsed_h))
        state["nudges"] += 1
        state["last_nudge_at"] = now
        print(f"Posted nudge #{state['nudges'] - 1}.")
    return state


def main():
    if not WEBHOOK_URL:
        print("SLACK_WEBHOOK_URL not set yet — nothing to do.")
        return
    if not JI_COOKIE:
        print("JI_COOKIE not set — would only see public snapshot. Aborting.")
        return

    now = time.time()
    bullets, html = fetch_bullets()
    bc = body_class(html)
    print(f"Fetched {len(bullets)} bullets from page. "
          f"Body class: '{bc}' (freeuser={'freeuser' in bc}).")

    # Guard: a logged-out / Cloudflare-challenged page silently returns the wrong
    # content. fetch_bullets() already tried to self-heal via login(); if we're
    # still on the auth wall, login itself is failing. Exit non-zero so the
    # workflow's 3-consecutive-failures alert eventually fires. (First-ever run
    # with no state is exempt — nothing to protect yet.)
    if STATE_FILE.exists() and looks_like_auth_wall(html, bullets):
        print("Auth wall persisted even after auto-login — failing the run.")
        prev = latest_state()
        alert_auth_failure(prev, now)
        sys.exit(1)

    if STATE_FILE.exists():
        settled = settled_fetch(bullets, html, latest_state().get("items"))
        if settled is None:
            print("Page still changing - leaving it for the next run.")
            return
        bullets, html = settled
        if looks_like_auth_wall(html, bullets):
            print("Auth wall on re-read - leaving it for the next run.")
            return

    page_updated_ts = parse_page_updated(html)
    if page_updated_ts:
        print("Page 'Last updated' = "
              f"{datetime.fromtimestamp(page_updated_ts, TZ).strftime('%Y-%m-%d %-I:%M %p ET')}")
    else:
        print("Could not parse the page's 'Last updated' banner.")

    current_ids = {bullet_id(plain) for plain, _ in bullets}

    if not STATE_FILE.exists():
        # First ever run — baseline silently, start the nudge clock now.
        state = {"seen": current_ids, "last_new": now, "nudges": 0,
                 "page_updated": page_updated_ts,
                 "items": {bullet_id(p): {"h": text_hash(p), "t": p}
                           for p, _ in bullets}}
        save_state(state)
        post_to_slack(
            WEBHOOK_URL,
            f":eyes: Watcher is live on <{PAGE_URL}|What We're Watching> "
            f"(tracking {len(bullets)} existing bullets). New updates will appear here.",
        )
        record(state)
        print(f"First run — baseline of {len(bullets)} bullets saved.")
        return

    prev = latest_state()
    seen = set(prev["seen"])
    prev_items = prev.get("items")  # None until the first run with edit detection
    current = {}
    for plain, formatted in bullets:
        current.setdefault(bullet_id(plain), (plain, formatted))

    new_bullets = [(bid, plain, formatted) for bid, (plain, formatted) in current.items()
                   if bid not in seen]

    edits = []  # (plain_new, formatted_new, plain_old)
    if prev_items is not None:
        # Same id, different full text: edited past the first 80 chars.
        for bid, (plain, formatted) in current.items():
            old = prev_items.get(bid)
            if old and old.get("h") != text_hash(plain):
                edits.append((plain, formatted, old.get("t", "")))
        # New id that closely matches a bullet that just left the page: edited
        # inside the first 80 chars. Post it as an update, not as new.
        gone = {bid: v for bid, v in prev_items.items() if bid not in current}
        still_new = []
        for bid, plain, formatted in new_bullets:
            best, best_r = None, 0.0
            for gid, g in gone.items():
                r = similarity(g.get("t", ""), plain)
                if r > best_r:
                    best, best_r = gid, r
            if best and best_r >= EDIT_MATCH_RATIO:
                edits.append((plain, formatted, gone.pop(best).get("t", "")))
                seen.add(bid)
            else:
                still_new.append((bid, plain, formatted))
        new_bullets = still_new

    # Post any newly-seen bullets to Slack (hash-based surfacing of new items).
    # This no longer touches the nudge clock — the nudge is driven purely by the
    # page's own 'Last updated' time below, so a mid-bullet edit can't reset it.
    posted = 0
    for bid, plain, formatted in new_bullets:
        post_to_slack(
            WEBHOOK_URL,
            f":newspaper: *New on <{PAGE_URL}|What We're Watching>:*\n{formatted}",
        )
        seen.add(bid)
        posted += 1
    if posted:
        print(f"Posted {posted} new bullet(s) to Slack.")

    if len(edits) > MAX_EDITS_PER_RUN:
        print(f"{len(edits)} bullets changed at once — looks like a page/template "
              f"change, not editorial fixes. Recording silently.")
    else:
        for plain, formatted, old_plain in edits:
            change = describe_change(old_plain, plain)
            post_to_slack(
                WEBHOOK_URL,
                f":pencil2: *Updated on <{PAGE_URL}|What We're Watching>:*\n{formatted}"
                + (f"\n_Changed:_ {change}" if change else ""),
            )
            posted += 1
        if edits:
            print(f"Posted {len(edits)} updated bullet(s) to Slack.")

    items = {bid: {"h": text_hash(plain), "t": plain}
             for bid, (plain, _) in current.items()}

    # Live Briefing nudge — measured against the page's own last-updated time.
    state = {
        "seen": seen,
        "last_new": prev.get("last_new"),
        "nudges": prev.get("nudges", 0),
        "alerted_at": prev.get("alerted_at"),
        "page_updated": prev.get("page_updated"),
        "last_nudge_at": prev.get("last_nudge_at"),
        "items": items,
    }
    before = (state["nudges"], state.get("page_updated"))
    state = maybe_nudge(state, now, page_updated_ts)
    after = (state["nudges"], state.get("page_updated"))
    if posted or after != before or items != prev_items:
        save_state(state)
        record(state)
    else:
        print("Nothing new to post; no nudge due.")


if __name__ == "__main__":
    main()
