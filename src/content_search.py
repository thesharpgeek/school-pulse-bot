"""
Search a curated set of YouTube channels for tutorial content matching
a topic, then return a small ranked list of links — with Khan Academy
prioritized to the top whenever it's in the result set.

We deliberately keep this module dependency-free (stdlib only) so it
runs identically on Lambda and locally without bundling extra wheels.

Why YouTube-only?
  Khan Academy's `/api/internal/search` was retired in 2025 and their
  GraphQL endpoint enforces a per-operation safelist (so direct
  programmatic search returns 400/403). Practically all of Khan's
  *video* content is also published on their YouTube channel, and
  "Khan Academy" is a member of our channel allowlist — so YouTube
  Data API search with channel filtering still surfaces Khan content
  reliably, just delivered as youtube.com URLs. We then rank Khan
  Academy results first.

Strategy:
  1. Hit YouTube Data API v3 (`search.list`) with `q="<topic> tutorial"`,
     pulling 4× the requested count.
  2. Post-filter by `channelTitle` against the allowlist.
  3. Sort Khan Academy results to the top.
  4. Cap at `max_results` total.

If the YouTube API key isn't configured (or is the placeholder
"REPLACE_ME"), we return [] and the calling Lambda explains the
situation rather than sending a half-broken message.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

log = logging.getLogger(__name__)


# Values we treat as "the key isn't really set." Avoids hammering YouTube
# with placeholders the user forgot to swap out, which would otherwise
# look identical to a real auth failure in the logs.
_PLACEHOLDER_KEYS = frozenset({"", "REPLACE_ME", "your-key-here", "AIza...your-key-or-blank-string..."})


# Curated YouTube channel titles. We match case-insensitively against
# the `channelTitle` field returned by YouTube search. Edit this list
# in source — it's intentionally part of the codebase rather than a
# secret so changes go through review.
DEFAULT_YOUTUBE_ALLOWLIST = frozenset(
    s.lower() for s in [
        "Khan Academy",
        "CrashCourse",
        "Crash Course",
        "Crash Course Kids",
        "TED-Ed",
        "3Blue1Brown",
        "Professor Leonard",
        "Eddie Woo",
        "Mathologer",
        "The Organic Chemistry Tutor",
        "Veritasium",
        "Bozeman Science",
        "Numberphile",
        "SmartEveryDay",      # common typo on the channel name
        "SmarterEveryDay",
        "MinutePhysics",
        "MinuteEarth",
        "AsapSCIENCE",
        "PBS Eons",
        "Vsauce",
    ]
)


@dataclass
class TutorialLink:
    title: str
    url: str
    source: str            # "khan" or "youtube"
    channel: str = ""
    duration: str = ""     # human-readable "10:24" if known
    description: str = ""


# ---------------- YouTube Data API v3 ----------------

_YT_SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"


def search_youtube(
    query: str,
    api_key: str,
    max_results: int = 3,
    allowlist: frozenset[str] = DEFAULT_YOUTUBE_ALLOWLIST,
    timeout: int = 10,
) -> list[TutorialLink]:
    """
    Search YouTube and return up to `max_results` videos whose
    `channelTitle` matches the allowlist. We over-fetch (max_results×4)
    so the post-filter has enough candidates.

    Returns [] (and logs a clear diagnostic) on any failure — the
    caller treats an empty result as "nothing to send today."
    """
    if not api_key or api_key in _PLACEHOLDER_KEYS:
        log.warning(
            "YouTube search skipped: api_key is missing or still set to a "
            "placeholder value. Update `youtube_api_key` in your secret."
        )
        return []

    params = urllib.parse.urlencode({
        "part": "snippet",
        "q": f"{query} tutorial",
        "type": "video",
        "safeSearch": "strict",
        "relevanceLanguage": "en",
        "maxResults": max(max_results * 4, 10),
        "key": api_key,
    })
    url = f"{_YT_SEARCH_URL}?{params}"
    try:
        with urllib.request.urlopen(_get(url), timeout=timeout) as r:
            body = json.loads(r.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        # Read the response body — Google embeds a useful "reason" string
        # in there (keyInvalid, accessNotConfigured, quotaExceeded, etc).
        snippet = ""
        try:
            snippet = e.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        log.warning(
            "YouTube search failed (HTTP %s) for %r — %s\nResponse: %s",
            e.code, query, _hint_for_youtube_status(e.code, snippet), snippet,
        )
        return []
    except Exception as e:
        log.warning("YouTube search failed for %r: %s", query, e)
        return []

    items = body.get("items") or []
    keep: list[TutorialLink] = []
    for it in items:
        snip = it.get("snippet") or {}
        channel = (snip.get("channelTitle") or "").strip()
        if channel.lower() not in allowlist:
            continue
        vid = (it.get("id") or {}).get("videoId")
        if not vid:
            continue
        keep.append(TutorialLink(
            title=_decode_entities(snip.get("title") or ""),
            url=f"https://www.youtube.com/watch?v={vid}",
            source="youtube",
            channel=channel,
            description=_decode_entities((snip.get("description") or "")[:200]),
        ))
    return keep


def _hint_for_youtube_status(code: int, body: str) -> str:
    """Translate a YouTube HTTP error into a one-line fix hint for the logs."""
    if code == 400:
        if "API key not valid" in body or "keyInvalid" in body:
            return ("400 keyInvalid — your API key is malformed or was deleted. "
                    "Regenerate it in Google Cloud Console → Credentials.")
        return ("400 — the most likely cause is a malformed key. Double-check "
                "the key in your secret has no whitespace.")
    if code == 403:
        if "accessNotConfigured" in body or "API has not been used" in body:
            return ("403 accessNotConfigured — enable 'YouTube Data API v3' in "
                    "Google Cloud Console → APIs & Services → Library, then wait ~1 min.")
        if "quotaExceeded" in body or "dailyLimitExceeded" in body:
            return "403 quotaExceeded — daily 10k-unit quota burned through; tomorrow it resets."
        if "ipRefererBlocked" in body or "API_KEY_HTTP_REFERRER_BLOCKED" in body:
            return ("403 ipRefererBlocked — your key has a referrer/IP restriction. "
                    "Remove application restrictions OR allow Lambda's outbound IPs.")
        return "403 — likely an API restriction on the key (allowed APIs / IPs / referrers)."
    return f"HTTP {code} from YouTube — see body below."


# ---------------- combined ranking ----------------

def find_tutorials(
    query: str,
    youtube_api_key: str | None,
    max_results: int = 3,
) -> list[TutorialLink]:
    """
    Sole entry-point used by the tutoring Lambda.

    Searches YouTube with the curated channel allowlist, then sorts
    results so a Khan Academy hit (if any) is at slot 1 — that gives
    you "Khan Academy first, allowlisted YouTube to fill the rest"
    in the message body even though we only hit one API.
    """
    yt = search_youtube(query, youtube_api_key or "", max_results=max_results * 2)
    if not yt:
        return []

    yt.sort(key=_khan_first_sort_key)
    return yt[:max_results]


def _khan_first_sort_key(link: TutorialLink) -> tuple[int, int]:
    """Stable sort: Khan Academy hits come first, everything else preserves order."""
    is_khan = "khan academy" in (link.channel or "").lower()
    return (0 if is_khan else 1, 0)


# ---------------- transport helper ----------------

def _get(url: str) -> urllib.request.Request:
    return urllib.request.Request(
        url,
        headers={
            "User-Agent": "school-pulse/1.0 tutoring-recs",
            "Accept": "application/json",
        },
    )


def _decode_entities(s: str) -> str:
    """YouTube snippet titles come pre-encoded (&amp;, &#39;, etc)."""
    import html
    return html.unescape(s)
