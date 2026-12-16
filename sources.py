"""Platform adapters: Instagram, TikTok and YouTube Shorts items -> one common post format."""
from __future__ import annotations

import os
import re
import time
from datetime import datetime, timedelta, timezone

import requests

PLATFORM_LABELS = {"instagram": "Instagram", "tiktok": "TikTok", "youtube": "YouTube Shorts"}
PLATFORM_ICONS = {"instagram": "📸", "tiktok": "🎵", "youtube": "▶️"}
YT_API = "https://www.googleapis.com/youtube/v3"


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- value helpers

def parse_ts(v):
    if not v:
        return None
    if isinstance(v, (int, float)):
        v = v / 1000 if v > 1e11 else v      # tolerate millisecond timestamps
        return datetime.fromtimestamp(v, tz=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def to_int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def to_float(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def blank_post(platform: str, pid: str, **kw) -> dict:
    """The one shape every platform is converted into."""
    post = {
        "platform": platform, "id": pid, "url": "", "caption": "", "display_url": "", "alt_urls": [],
        "views": 0, "likes": 0, "likes_hidden": False, "like_ratio": 0.0,
        "shares": None, "saves": None, "comments": None, "duration": None, "ts": None,
        "owner": "", "is_video": True, "followers": None, "outlier": None, "trusted": False,
    }
    post.update(kw)
    post["like_ratio"] = post["likes"] / post["views"] if post["views"] else 0.0
    if post["followers"] and post["views"]:
        post["outlier"] = post["views"] / post["followers"]
    return post


# --------------------------------------------------------------------------- Instagram

def normalize_instagram(item: dict) -> dict | None:
    pid = str(item.get("shortCode") or item.get("code") or item.get("id") or "").strip()
    if not pid:
        return None
    views = max(to_int(item.get("videoPlayCount")), to_int(item.get("playCount")),
                to_int(item.get("igPlayCount")), to_int(item.get("videoViewCount")),
                to_int(item.get("viewsCount")))
    raw_likes = item.get("likesCount")
    hidden = raw_likes is None or to_int(raw_likes) < 0
    shares = max(to_int(item.get("sharesCount")), to_int(item.get("reshareCount")),
                 to_int(item.get("shareCount")))
    comments = item.get("commentsCount")
    is_video = (
        str(item.get("type", "")).lower() == "video"
        or str(item.get("productType", "")).lower() in ("clips", "reels")
        or bool(item.get("videoUrl")) or bool(item.get("isVideo")) or views > 0
    )
    owner = (item.get("ownerUsername") or (item.get("owner") or {}).get("username") or "").lower()
    return blank_post(
        "instagram", pid,
        url=item.get("url") or f"https://www.instagram.com/reel/{pid}/",
        caption=item.get("caption") or "",
        display_url=item.get("displayUrl") or item.get("thumbnailUrl") or "",
        views=views, likes=0 if hidden else to_int(raw_likes), likes_hidden=hidden,
        shares=shares or None,
        comments=to_int(comments) if comments is not None and to_int(comments) >= 0 else None,
        duration=to_float(item.get("videoDuration") or item.get("duration")),
        ts=parse_ts(item.get("timestamp") or item.get("takenAtTimestamp")),
        owner=owner, is_video=is_video)


# --------------------------------------------------------------------------- TikTok

def normalize_tiktok(item: dict) -> dict | None:
    pid = str(item.get("id") or "").strip()
    if not pid:
        return None
    author = item.get("authorMeta") or {}
    video = item.get("videoMeta") or {}
    owner = str(author.get("name") or author.get("nickName") or "").lower()
    raw_likes = item.get("diggCount")
    hidden = raw_likes is None or to_int(raw_likes) < 0
    covers = [u for u in (video.get("originalCoverUrl"), video.get("coverUrl")) if u]
    return blank_post(
        "tiktok", f"tt:{pid}",
        url=item.get("webVideoUrl") or f"https://www.tiktok.com/@{owner}/video/{pid}",
        caption=item.get("text") or "",
        display_url=covers[0] if covers else "", alt_urls=covers[1:],
        views=to_int(item.get("playCount")), likes=0 if hidden else to_int(raw_likes), likes_hidden=hidden,
        shares=to_int(item.get("shareCount")) or None, saves=to_int(item.get("collectCount")) or None,
        comments=to_int(item.get("commentCount")) if item.get("commentCount") is not None else None,
        duration=to_float(video.get("duration")),
        ts=parse_ts(item.get("createTimeISO") or item.get("createTime")),
        owner=owner, followers=to_int(author.get("fans")) or None)


# --------------------------------------------------------------------------- YouTube Shorts (free Data API)

def parse_iso_duration(s: str) -> float | None:
    m = re.fullmatch(r"P(?:\d+D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "")
    if not m or not any(m.groups()):
        return None
    h, mi, sec = (int(x or 0) for x in m.groups())
    return float(h * 3600 + mi * 60 + sec)


def yt_get(path: str, params: dict) -> dict:
    last = None
    for attempt in range(2):
        try:
            r = requests.get(f"{YT_API}/{path}", params=params, timeout=30)
            if r.status_code == 200:
                return r.json()
            try:
                msg = r.json().get("error", {}).get("message", r.text[:200])
            except ValueError:
                msg = r.text[:200]
            last = RuntimeError(f"YouTube API {r.status_code}: {msg}")
            if r.status_code in (400, 401, 403, 404):
                break
        except requests.RequestException as e:
            last = e
        time.sleep(3)
    raise last


def fetch_youtube(cfg: dict, since: datetime):
    """Returns (posts, warnings, quota_units_used). Free: 10,000 quota units/day, a search costs 100."""
    yt = cfg["youtube"]
    key = os.getenv("YOUTUBE_API_KEY", "").strip()
    if not yt.get("enabled") or not yt.get("queries"):
        return [], [], 0
    if not key:
        return [], ["YouTube Shorts skipped: add a free YOUTUBE_API_KEY secret to include them."], 0

    warnings: list[str] = []
    units = 0
    ids: list[str] = []
    after = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for q in yt["queries"]:
        params = {"part": "snippet", "q": f"{q} #shorts", "type": "video", "videoDuration": "short",
                  "order": "viewCount", "publishedAfter": after, "key": key,
                  "maxResults": min(50, int(yt["results_per_query"]))}
        if yt.get("region"):
            params["regionCode"] = yt["region"]
        try:
            data = yt_get("search", params)
            units += 100
            ids += [i["id"]["videoId"] for i in data.get("items", []) if i.get("id", {}).get("videoId")]
        except Exception as e:  # noqa: BLE001
            warnings.append(f"YouTube search '{q}' failed: {str(e)[:150]}")
            if "quota" in str(e).lower():
                break
    ids = list(dict.fromkeys(ids))[: int(yt["max_videos"])]
    if not ids:
        return [], warnings, units

    videos: list[dict] = []
    for i in range(0, len(ids), 50):
        try:
            data = yt_get("videos", {"part": "snippet,contentDetails,statistics",
                                     "id": ",".join(ids[i:i + 50]), "key": key})
            units += 1
            videos += data.get("items", [])
        except Exception as e:  # noqa: BLE001
            warnings.append(f"YouTube video lookup failed: {str(e)[:150]}")
    short = [v for v in videos
             if (parse_iso_duration(v.get("contentDetails", {}).get("duration", "")) or 9999) <= float(yt["max_duration"])]

    subs: dict[str, int] = {}
    channel_ids = list(dict.fromkeys(v["snippet"]["channelId"] for v in short if v.get("snippet")))
    for i in range(0, len(channel_ids), 50):
        try:
            data = yt_get("channels", {"part": "statistics", "id": ",".join(channel_ids[i:i + 50]), "key": key})
            units += 1
            for c in data.get("items", []):
                st = c.get("statistics", {})
                if not st.get("hiddenSubscriberCount") and st.get("subscriberCount"):
                    subs[c["id"]] = to_int(st["subscriberCount"])
        except Exception as e:  # noqa: BLE001
            warnings.append(f"YouTube channel lookup failed (no outlier scores for some): {str(e)[:120]}")

    posts = []
    for v in short:
        sn, st = v.get("snippet", {}), v.get("statistics", {})
        vid = v["id"]
        thumbs = sn.get("thumbnails", {})
        best = (thumbs.get("high") or thumbs.get("medium") or thumbs.get("default") or {}).get("url", "")
        raw_likes = st.get("likeCount")
        posts.append(blank_post(
            "youtube", f"yt:{vid}",
            url=f"https://www.youtube.com/shorts/{vid}", caption=sn.get("title") or "",
            display_url=f"https://i.ytimg.com/vi/{vid}/hq2.jpg", alt_urls=[best] if best else [],
            views=to_int(st.get("viewCount")), likes=to_int(raw_likes), likes_hidden=raw_likes is None,
            comments=to_int(st.get("commentCount")) if st.get("commentCount") is not None else None,
            duration=parse_iso_duration(v.get("contentDetails", {}).get("duration", "")),
            ts=parse_ts(sn.get("publishedAt")), owner=str(sn.get("channelTitle") or "").lower(),
            followers=subs.get(sn.get("channelId"))))
    log(f"YouTube: {len(ids)} found, {len(posts)} are Shorts of {yt['max_duration']}s or less; "
        f"~{units} quota units used (free allowance 10,000/day)")
    return posts, warnings, units
