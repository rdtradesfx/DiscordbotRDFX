"""Hook knowledge for the content-ideas bot.

- Ryan's hook library and the prompt used to write new hooks
- De-duplication so no hook is ever repeated (library, previous weeks, this week)
- Cover-frame reading: on-screen text + layout + category (Claude vision, or easyocr)
- Original hook generation with Claude
"""
from __future__ import annotations

import base64
import json
import os
import re
from difflib import SequenceMatcher
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
LIBRARY_PATH = ROOT / "hook_library.json"
PROMPT_PATH = ROOT / "hook_prompt.md"

CATEGORIES = ("motivation", "business", "relatable", "funny", "controversial")
LAYOUTS = ("broll_text", "talking_head", "screen_recording", "meme_image", "other")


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
    return {"hooks": hooks, "banned_terms": [str(t) for t in data.get("banned_terms", [])]}


class HookBook:
    """Everything a new hook must NOT repeat: Ryan's library, past weeks, and this week's list."""

    def __init__(self, library: dict, history: list[str]):
        self.known = [("your hook library", h["text"]) for h in library["hooks"]]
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

class CoverReader:
    """Reads the cover frame: on-screen text, layout (is it b-roll?) and topic category.

    With ANTHROPIC_API_KEY: one Claude vision call returns all three.
    Without: easyocr gives the text only, so b-roll/category detection is skipped.
    """

    VISION_PROMPT = (
        "This is the cover frame of an Instagram reel. Return ONLY a JSON object with three keys.\n"
        '"text": the text overlaid on the image, exactly as written, in reading order, as one string. '
        "Ignore watermarks, usernames and app buttons. Use an empty string if there is no overlaid text.\n"
        '"layout": one of "broll_text" (cinematic or lifestyle footage with text overlaid and nobody '
        'talking to camera), "talking_head" (a person speaking to camera, with or without subtitles), '
        '"screen_recording", "meme_image" (a static meme, screenshot or photo with a caption), "other".\n'
        '"category": the topic of the text, one of "motivation", "business", "relatable", "funny", '
        '"controversial", "other".'
    )

    def __init__(self, cfg: dict):
        self.key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        self.model = cfg["vision_model"]
        self.budget = int(cfg["max_ocr_images"])
        self.require_text = bool(cfg["require_screen_text"])
        self.used = 0
        self._client = None
        self._reader = None

    @property
    def mode(self) -> str:
        return "Claude vision" if self.key else "easyocr (text only)"

    def ensure(self, p: dict) -> None:
        """Sets p['hook'], p['hook_source'], p['layout'], p['category'], p['thumb']. Idempotent."""
        if p.get("analysed"):
            return
        p["analysed"] = True
        p.update(thumb=download(p["display_url"]), layout=None, category=None, hook="", hook_source="none")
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
            model=self.model, max_tokens=400,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": sniff_mime(image),
                                             "data": base64.b64encode(image).decode()}},
                {"type": "text", "text": self.VISION_PROMPT},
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
            .replace("{{BANNED_TERMS}}", ", ".join(library["banned_terms"]) or "(none)"))


def format_references(posts: list[dict]) -> str:
    lines = []
    for i, p in enumerate(posts, 1):
        bits = [f"{human(p['views'])} views"]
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
        lines.append(f'[{i}] "{p["hook"]}" ({", ".join(bits)})')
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
    """Returns (hooks, note). Every hook is checked against the library, past weeks, this week's
    scraped hooks and each other, so nothing repeats. Retries once if too many are rejected."""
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
