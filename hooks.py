"""Hook knowledge for the content-ideas bot.

- Ryan's hook library, proven viral examples, and the prompt used to write new hooks
- De-duplication so no hook is ever repeated (library, examples, previous weeks, this week)
- Cover-frame reading: on-screen text + layout + topic + niche relevance (Claude vision, or easyocr)
- Original hook generation with Claude
"""
from __future__ import annotations

import base64
import json
import os
import re
import statistics
from difflib import SequenceMatcher
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
LIBRARY_PATH = ROOT / "hook_library.json"
PROMPT_PATH = ROOT / "hook_prompt.md"

CATEGORIES = ("motivation", "business", "relatable", "funny", "controversial")
LAYOUTS = ("broll_text", "talking_head", "screen_recording", "meme_image", "other")

# Words that mark a post as being in the money / business / motivation / relatable niche.
# Only used when Claude vision is not available.
NICHE_KEYWORDS = [
    "money", "rich", "broke", "millionaire", "millionaires", "million", "billionaire", "wealth", "wealthy",
    "salary", "paid", "income", "business", "businesses", "entrepreneur", "ceo", "startup", "founder",
    "clients", "sales", "agency", "trading", "trader", "traders", "trade", "chart", "candles", "profit",
    "invest", "investing", "9 to 5", "9-5", "nine to five", "boss", "job", "quit", "locked in",
    "mindset", "discipline", "success", "successful", "motivation", "goals", "luck", "lucky", "hate you",
    "haters", "inspiration", "kids", "friend", "friends", "loyal", "office", "laptop", "chatgpt",
    "grind", "hustle", "work hard", "working hard", "bro", "bros", "pops", "future", "dream", "dreams",
]


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- small helpers

def squash(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def human(n: float) -> str:
    n = float(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return f"{int(n)}"


def sniff_mime(b: bytes) -> str:
    if b[:2] == b"\xff\xd8":
        return "image/jpeg"
    if b[:4] == b"\x89PNG":
        return "image/png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def download(url: str) -> bytes | None:
    if not url:
        return None
    try:
        r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        return r.content or None
    except Exception as e:  # noqa: BLE001
        log(f"Thumbnail download failed: {type(e).__name__}: {str(e)[:120]}")
        return None


def parse_json_object(text: str):
    """Pull the first JSON object/array out of a model reply (tolerates code fences)."""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.I)
    starts = [i for i in (t.find("{"), t.find("[")) if i != -1]
    if not starts:
        return None
    start = min(starts)
    end = max(t.rfind("}"), t.rfind("]"))
    if end <= start:
        return None
    try:
        return json.loads(t[start:end + 1])
    except json.JSONDecodeError:
        return None


def keyword_relevance(text: str) -> int:
    """Crude niche fit (3 or 8) used only when Claude vision is unavailable."""
    t = f" {(text or '').lower()} "
    if "$" in t:
        return 8
    for k in NICHE_KEYWORDS:
        if re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", t):
            return 8
    return 3


# --------------------------------------------------------------------------- similarity

def _tokens(s: str) -> list[str]:
    s = (s or "").lower().replace("'", "").replace("’", "")
    return re.sub(r"[^a-z0-9$ ]+", " ", s).split()


def too_similar(a: str, b: str, ngram: int = 6, ratio: float = 0.72, jaccard: float = 0.6) -> bool:
    """True if two hooks share a long phrase, most of their words, or are near-identical."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    if len(ta) >= ngram and len(tb) >= ngram:
        grams_a = {tuple(ta[i:i + ngram]) for i in range(len(ta) - ngram + 1)}
        grams_b = {tuple(tb[i:i + ngram]) for i in range(len(tb) - ngram + 1)}
        if grams_a & grams_b:
            return True
    sa, sb = set(ta), set(tb)
    if len(sa & sb) / len(sa | sb) >= jaccard:
        return True
    return SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio() >= ratio


def has_banned(text: str, banned: list[str]) -> str | None:
    for term in banned:
        if re.search(rf"\b{re.escape(term)}\b", text, flags=re.I):
            return term
    return None


# --------------------------------------------------------------------------- library + memory of past hooks

def load_library() -> dict:
    try:
        data = json.loads(LIBRARY_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError) as e:
        log(f"hook_library.json not usable ({type(e).__name__}); continuing without it")
        data = {}
    hooks = []
    for h in data.get("hooks", []):
        if isinstance(h, str):
            h = {"text": h}
        if isinstance(h, dict) and squash(h.get("text", "")):
            hooks.append(h)
    examples = [e for e in data.get("viral_examples", []) if isinstance(e, dict) and squash(e.get("text", ""))]
    return {"hooks": hooks, "banned_terms": [str(t) for t in data.get("banned_terms", [])],
            "viral_examples": examples}


class HookBook:
    """Everything a new hook must NOT repeat: Ryan's library, proven examples, past weeks, this week."""

    def __init__(self, library: dict, history: list[str]):
        self.known = [("your hook library", h["text"]) for h in library["hooks"]]
        self.known += [("one of your viral examples", e["text"]) for e in library.get("viral_examples", [])]
        self.known += [("a hook sent in a previous week", t) for t in history]
        self.run: list[tuple[str, str]] = []

    def clash(self, text: str) -> str | None:
        for label, other in self.known + self.run:
            if too_similar(text, other):
                return label
        return None

    def remember(self, text: str, label: str = "this week's list") -> None:
        self.run.append((label, text))


# --------------------------------------------------------------------------- cover-frame reading

def build_vision_prompt(niche: str, examples: list[dict]) -> str:
    sample = [e["text"] for e in examples if e.get("likes")][:12]
    bullets = "\n".join(f'- "{squash(t)}"' for t in sample)
    return (
        "This is the cover frame of a short video (Instagram Reel, TikTok or YouTube Short). "
        "Return ONLY a JSON object with five keys.\n"
        '"text": the text overlaid on the image, exactly as written, in reading order, as one string. '
        "Ignore watermarks, usernames and app buttons. Use an empty string if there is no overlaid text.\n"
        '"layout": one of "broll_text" (cinematic or lifestyle footage with text overlaid and nobody '
        'talking to camera), "talking_head" (a person speaking to camera, with or without subtitles), '
        '"screen_recording", "meme_image" (a static meme, screenshot or photo with a caption), "other".\n'
        '"category": the topic of the text, one of "motivation", "business", "relatable", "funny", '
        '"controversial", "other".\n'
        '"relevance": an integer 0 to 10 for how well the on-screen text fits this niche: '
        f"{niche}\n"
        "Score 8 to 10 when it is clearly in the niche and works as a standalone hook, like the examples below. "
        "Score 5 to 7 when it is partly related or the hook is weak. Score 0 to 4 when it is off-topic "
        "(pets, dance, sport, politics, news, random memes with no money or ambition angle, product ads).\n"
        '"promo": true if the on-screen text is mainly an advert or call to action (for example "comment X to '
        'join", "link in bio", discount codes), otherwise false.\n'
        "Examples of on-screen text that fit the niche very well:\n" + bullets)


class CoverReader:
    """Reads the cover frame: on-screen text, layout, topic and niche relevance.

    With ANTHROPIC_API_KEY: one Claude vision call returns everything.
    Without: easyocr gives the text only, so layout, topic and relevance checks fall back to keywords.
    """

    def __init__(self, cfg: dict, library: dict | None = None):
        self.key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        self.model = cfg["vision_model"]
        self.budget = int(cfg["max_ocr_images"])
        self.require_text = bool(cfg["require_screen_text"])
        self.prompt = build_vision_prompt(cfg["niche"], (library or {}).get("viral_examples", []))
        self.used = 0
        self._client = None
        self._reader = None

    @property
    def mode(self) -> str:
        return "Claude vision" if self.key else "easyocr (text only)"

    def ensure(self, p: dict) -> None:
        """Sets hook, hook_source, layout, category, relevance, promo, thumb. Idempotent."""
        if p.get("analysed"):
            return
        p["analysed"] = True
        p.update(thumb=None, layout=None, category=None, relevance=None, promo=False,
                 hook="", hook_source="none")
        for url in [p["display_url"], *p.get("alt_urls", [])]:
            p["thumb"] = download(url)
            if p["thumb"]:
                break
        text, ran_ok = "", False
        if p["thumb"] and self.used < self.budget:
            self.used += 1
            try:
                info = self._analyse(p["thumb"])
                text = squash(info.get("text", ""))
                layout = str(info.get("layout", "")).strip().lower().replace(" ", "_")
                category = str(info.get("category", "")).strip().lower()
                p["layout"] = (layout if layout in LAYOUTS else "other") if layout else None
                p["category"] = category if category in CATEGORIES else None
                try:
                    p["relevance"] = max(0, min(10, int(round(float(info["relevance"])))))
                except (KeyError, TypeError, ValueError):
                    p["relevance"] = None
                p["promo"] = bool(info.get("promo", False))
                ran_ok = True
            except Exception as e:  # noqa: BLE001
                log(f"Cover reading failed for {p['id']}: {type(e).__name__}: {str(e)[:120]}")
        if text:
            p["hook"], p["hook_source"] = text, "on-screen text"
        elif ran_ok and self.require_text:
            p["hook"], p["hook_source"] = "", "none"
        else:
            first = next((ln for ln in p["caption"].splitlines() if ln.strip()), "")
            p["hook"], p["hook_source"] = squash(re.sub(r"#\w+", "", first)), "caption"

    def _analyse(self, image: bytes) -> dict:
        if self.key:
            try:
                return self._vision(image)
            except Exception as e:  # noqa: BLE001
                log(f"Claude vision failed ({type(e).__name__}: {str(e)[:120]}); falling back to easyocr")
        return {"text": self._easyocr(image)}

    def _vision(self, image: bytes) -> dict:
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic(api_key=self.key)
        msg = self._client.messages.create(
            model=self.model, max_tokens=500,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": sniff_mime(image),
                                             "data": base64.b64encode(image).decode()}},
                {"type": "text", "text": self.prompt},
            ]}])
        data = parse_json_object("".join(getattr(b, "text", "") for b in msg.content))
        if not isinstance(data, dict):
            raise ValueError("vision reply was not JSON")
        return data

    def _easyocr(self, image: bytes) -> str:
        if self._reader is None:
            import easyocr
            self._reader = easyocr.Reader(["en"], gpu=False, verbose=False)
        return " ".join(self._reader.readtext(image, detail=0, paragraph=True))


# --------------------------------------------------------------------------- original hook writing

def format_viral_examples(examples: list[dict]) -> str:
    """The proven examples with their numbers, plus a one-line summary of how sends compare to likes."""
    ratios, lines = [], []
    for e in examples:
        bits = [x for x in (e.get("creator"), e.get("platform")) if x]
        if e.get("likes"):
            bits.append(f"{human(e['likes'])} likes")
        if e.get("shares"):
            bits.append(f"{human(e['shares'])} sends")
            if e.get("likes"):
                ratios.append(e["shares"] / e["likes"])
        lines.append(f'- "{squash(e["text"])}" ({", ".join(bits)})')
    summary = ""
    if ratios:
        summary = (f"Across these examples, sends ran from {min(ratios) * 100:.0f}% to {max(ratios) * 100:.0f}% of "
                   f"likes (median {statistics.median(ratios) * 100:.0f}%), while comments were under 1% of likes. "
                   "Sends are what these hooks are built for.\n")
    return summary + "\n".join(lines)


def build_system_prompt(n: int, library: dict) -> str:
    template = PROMPT_PATH.read_text(encoding="utf-8")
    lines = []
    for i, h in enumerate(library["hooks"], 1):
        block = f'{i}. "{squash(h["text"])}"'
        for key, label in (("pattern", "pattern"), ("why", "why it works"), ("share_trigger", "share trigger")):
            if h.get(key):
                block += f"\n   {label}: {h[key]}"
        lines.append(block)
    return (template.replace("{{N}}", str(n))
            .replace("{{LIBRARY}}", "\n".join(lines) or "(none provided)")
            .replace("{{VIRAL_EXAMPLES}}", format_viral_examples(library.get("viral_examples", [])) or "(none)")
            .replace("{{BANNED_TERMS}}", ", ".join(library["banned_terms"]) or "(none)"))


def format_references(posts: list[dict]) -> str:
    lines = []
    for i, p in enumerate(posts, 1):
        bits = [p.get("platform", ""), f"{human(p['views'])} views"]
        if not p.get("likes_hidden"):
            bits.append(f"{p['like_ratio'] * 100:.1f}% likes")
        if p.get("shares"):
            bits.append(f"{p['shares'] / p['views'] * 100:.2f}% shares")
        if p.get("outlier"):
            bits.append(f"{p['outlier']:.1f}x its account's follower count")
        if p.get("duration"):
            bits.append(f"{p['duration']:.0f}s")
        if p.get("category"):
            bits.append(p["category"])
        lines.append(f'[{i}] "{p["hook"]}" ({", ".join(b for b in bits if b)})')
    return "\n".join(lines)


def build_user_message(refs: list[dict], recent: list[str], avoid: list[str], n: int) -> str:
    parts = ["<reference_hooks>\n" + (format_references(refs) or
             "(none this week: rely on Ryan's list and the rules above)") + "\n</reference_hooks>"]
    if recent:
        parts.append("<recent_hooks_already_used>\n" + "\n".join(f"- {t}" for t in recent[-60:])
                     + "\n</recent_hooks_already_used>")
    if avoid:
        parts.append("<rejected_drafts_do_not_repeat_or_resemble>\n" + "\n".join(f"- {t}" for t in avoid)
                     + "\n</rejected_drafts_do_not_repeat_or_resemble>")
    parts.append(f"Write {n} new hooks now.")
    return "\n\n".join(parts)


def generate_hooks(cfg: dict, book: HookBook, references: list[dict], recent: list[str], n: int):
    """Returns (hooks, note). Every hook is checked against the library, viral examples, past weeks,
    this week's scraped hooks and each other, so nothing repeats. Retries once if too many are rejected."""
    key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not key:
        return [], "no ANTHROPIC_API_KEY set"
    import anthropic
    client = anthropic.Anthropic(api_key=key)
    library = load_library()
    max_words = int(cfg["hook_max_words"])
    accepted: list[dict] = []
    avoid: list[str] = []
    dropped = 0

    for _ in range(2):
        need = n - len(accepted)
        if need <= 0:
            break
        ask = need + max(3, need // 2)
        reply = client.messages.create(
            model=cfg["hook_model"], max_tokens=4000,
            system=build_system_prompt(ask, library),
            messages=[{"role": "user", "content": build_user_message(references, recent, avoid, ask)}])
        data = parse_json_object("".join(getattr(b, "text", "") for b in reply.content))
        items = data.get("hooks", []) if isinstance(data, dict) else (data or [])
        for it in items if isinstance(items, list) else []:
            if not isinstance(it, dict):
                continue
            text = squash(str(it.get("text", ""))).strip('"“”')
            words = len(text.split())
            reason = None
            if not 3 <= words <= max_words:
                reason = "length"
            elif has_banned(text, library["banned_terms"]):
                reason = "banned term"
            elif book.clash(text):
                reason = "repeat"
            elif any(too_similar(text, a["text"]) for a in accepted):
                reason = "repeat"
            if reason:
                dropped += 1
                avoid.append(text)
                continue
            category = str(it.get("category", "")).strip().lower()
            accepted.append({
                "text": text,
                "category": category if category in CATEGORIES else "other",
                "pattern": squash(str(it.get("pattern", ""))),
                "share_trigger": squash(str(it.get("share_trigger", ""))),
                "broll": squash(str(it.get("broll", ""))),
            })
            book.remember(text)
    note = f"{dropped} drafts rejected as repeats/too long/off-brand" if dropped else ""
    return accepted[:n], note
