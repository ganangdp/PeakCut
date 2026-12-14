"""The language of what a clip says and what it is posted with: captions, the heading, and the post text.

Three settings, each picked in three places:

    cap_lang       the captions drawn on the video
    hook_lang      the big text (heading) drawn on the video
    metadata_lang  the title, description and hashtags of the post

A value is a language from `brain.CAP_LANGS`, `"auto"` (the language the video is spoken in, as before), or `""`
(inherit: the next level down decides). A video's own pick wins over its streamer's, which wins over the account's
own setting, which wins over the server's default (`PEAKCUT_DEFAULT_*_LANG`, `"auto"` unless set).

Nothing here translates anything or calls an AI: it only works out which language is wanted, checks that the text
that came back really is in it, and keeps highlight words matching the captions that are drawn.
"""
import re

from . import brain, config

FIELDS = ("cap_lang", "hook_lang", "metadata_lang")
AUTO, INHERIT = "auto", ""


def known(value) -> bool:
    """Is this one of the values the settings accept?"""
    v = str(value or "").strip().lower()
    return v in ("", "inherit", AUTO) or v in brain.CAP_LANGS


def normalize(value) -> str:
    """A saved value as it is used: "" inherits, "auto" is as spoken, a known code is itself.
    Anything unknown inherits (it can never turn into a language nobody picked)."""
    v = str(value or "").strip().lower()
    if v in ("", "inherit"):
        return INHERIT
    if v == AUTO:
        return AUTO
    return v if v in brain.CAP_LANGS else INHERIT


def label(value) -> str:
    v = normalize(value)
    return "Auto (as spoken)" if v == AUTO else "Inherit default" if v == INHERIT else brain.CAP_LANGS.get(v, v)


def _config_default(field: str) -> str:
    """The server's own default, before anyone has picked one: PEAKCUT_DEFAULT_CAP_LANG and friends."""
    v = normalize(getattr(config, "DEFAULT_" + field.upper(), AUTO))
    return v if v != INHERIT else AUTO


def global_values() -> dict:
    """The account's settings, with the server's default standing in where the account left it as inherit."""
    saved = {}
    try:
        from . import accounts
        saved = accounts.settings()
    except Exception:  # noqa: BLE001 - no signed-in user (a test, a script): the server default is enough
        saved = {}
    return {k: (normalize(saved.get(k)) or _config_default(k)) for k in FIELDS}


def creator_values(creator) -> dict:
    """What a streamer picked. A streamer saved before output languages existed kept captions "as spoken": that is
    what its empty cap_lang meant then, so it is read as auto rather than inherit."""
    if not creator:
        return {}
    if creator.get("outlang_v"):
        return {k: creator.get(k) for k in FIELDS}
    cap = normalize(creator.get("cap_lang"))
    return {"cap_lang": cap or AUTO, "hook_lang": AUTO, "metadata_lang": AUTO}


def job_values(job) -> dict:
    """What this video picked. Jobs saved before the new settings kept cap_lang "" as as-spoken: same rule."""
    o = (job or {}).get("options") or {}
    if (job or {}).get("out_lang") or o.get("outlang_v"):
        return {k: o.get(k) for k in FIELDS}
    cap = normalize(o.get("cap_lang"))
    return {"cap_lang": cap or AUTO, "hook_lang": AUTO, "metadata_lang": AUTO}


def resolve(global_defaults: dict, creator: dict = None, job: dict = None) -> dict:
    """Per video, then per streamer, then the account, then the server default. Always three real values."""
    out = {}
    for k in FIELDS:
        v = normalize((job or {}).get(k))
        if not v:
            v = normalize((creator or {}).get(k))
        if not v:
            v = normalize((global_defaults or {}).get(k))
        out[k] = v or _config_default(k)
    return out


def for_job(job) -> dict:
    """The three languages a video, a recording or a clip is made in. A job keeps what it was started with, so a
    change made later (a new default, a streamer's new pick) only affects work started after it."""
    snap = (job or {}).get("out_lang")
    if isinstance(snap, dict) and any(normalize(snap.get(k)) for k in FIELDS):
        return {k: (normalize(snap.get(k)) or AUTO) for k in FIELDS}
    creator = None
    try:
        from . import creators
        creator = creators.get(job.get("creator")) if (job or {}).get("creator") else None
    except Exception:  # noqa: BLE001 - a bare job in a test, or no signed-in user
        creator = None
    return resolve(global_values(), creator_values(creator), job_values(job))


# ---------------------------------------------------------------- does the text really use that language?
_ARABIC = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_OTHER = re.compile(r"[\u0370-\u03FF\u0400-\u04FF\u3040-\u30FF\u3400-\u9FFF\uAC00-\uD7A3]")

_STOP = {
    "en": set("the a an and or but if then than that this these those is are was were be been being have has had do does "
              "did will would can could should not no yes you your he she it we they i me my our him her them us of to "
              "in on at for with from by as about into over after before out up down what who why how when where which".split()),
    "es": set("que de la el los las un una unos unas y en es por para con no se su sus lo como pero mas más ya yo tu mi "
              "esto eso hay muy cuando porque al del le les me te nos os esta este".split()),
    "pt": set("que de a o os as um uma uns umas e em é por para com não se seu sua lo como mas já eu você vocês ele ela "
              "isso há muito quando porque do da dos das no na".split()),
    "fr": set("que de la le les un une des et en est pour par avec ne pas se son sa ce cette il elle nous vous ils elles "
              "je tu mon ton mais ou où quand parce très ça c'est".split()),
    "de": set("der die das den dem des ein eine einen einem einer und oder aber wenn dann dass ist sind war waren sein "
              "hat haben hatte nicht kein keine ich du er sie es wir ihr mich dich sich mit von zu für auf aus bei nach "
              "über noch nur sehr wie was wo warum weil".split()),
    "it": set("che di la il lo gli le un una e è per con non si suo sua questo questa io tu lui lei noi voi loro ma o "
              "dove quando perché molto già del della dei delle nel nella".split()),
    "id": set("yang dan di ke dari ini itu saya aku kamu tidak tak untuk dengan ada apa banget sih nya aja udah gak "
              "nggak kalau jadi bisa sudah juga kita kalian dia mereka mau lagi sama sangat sekali akan tapi karena "
              "banyak orang waktu sekarang".split()),
    "tr": set("bir ve bu da de için ile çok daha gibi ama ne var yok ben sen o biz siz onlar değil mi ki sonra kadar "
              "şey olan olarak".split()),
    "rom": set("yaar kya nahi nahin bhai hai hain toh aur mein tha thi raha rahi karo kiya gaya bahut accha acha kyun "
               "kaise abhi phir woh ye yeh hum tum aap kuch sab matlab theek lekin par".split()),
}


def _letters(text: str) -> str:
    return "".join(ch for ch in str(text or "") if ch.isalpha())


def script_ok(text: str, lang: str) -> bool:
    """Is the text written in the script that language is normally written in? Too short to tell: yes."""
    letters = _letters(text)
    if len(letters) < 6:
        return True
    arabic, dev, other = len(_ARABIC.findall(text)), len(_DEVANAGARI.findall(text)), len(_OTHER.findall(text))
    if lang == "ur":
        return arabic / len(letters) >= 0.5
    if lang == "hi":
        return dev / len(letters) >= 0.5
    return (arabic + dev + other) / len(letters) <= 0.3


def language_state(text: str, lang: str) -> str:
    """How sure are we about this text's language: "ok" (it is the target), "wrong" (clearly another), or "unknown".

    "unknown" is important: a short or name-heavy line cannot be judged, and a field already known to be wrong must
    not become "fine" merely because a later check could not tell either way."""
    code = normalize(lang)
    if code in (AUTO, INHERIT):
        return "ok"
    text = str(text or "")
    letters = _letters(text)
    if len(letters) < 3:
        return "unknown"
    if not script_ok(text, code):
        return "wrong"
    if code in ("ur", "hi"):          # script_ok already proved the script
        return "ok"
    if code == "rom":                 # Hinglish includes English words by nature
        return "ok"
    words = re.findall(r"[^\W\d_]+", text.lower(), re.UNICODE)
    if not words:
        return "unknown"
    mine = _STOP.get(code, set())
    target = sum(1 for w in words if w in mine)
    target_share = target / len(words)
    best_share = 0.0
    for other, stop in _STOP.items():
        if other == code:
            continue
        got = sum(1 for w in words if w in stop) / len(words)
        if got > best_share:
            best_share = got
    if best_share >= 0.45 and target_share <= 0.10:
        return "wrong"
    if target >= 1 and target_share >= 0.10:
        return "ok"
    return "unknown"


def looks_wrong(text: str, lang: str) -> bool:
    """Clearly another language than the one asked for. Kept for callers that want a yes/no answer."""
    return language_state(text, lang) == "wrong"


def text_ok(text: str, lang: str) -> bool:
    return language_state(text, lang) != "wrong"


def mark_edited(clip: dict, changed) -> None:
    """Remember exactly which post-text fields a person changed (ownership only: it stops the AI replacing them).
    It does not excuse a field from the language check; that is a separate question. Changing only hashtags must not
    mark the title or description as written by a person."""
    changed = set(changed or ())
    if not changed & {"title", "description", "hashtags"}:
        return
    clip.setdefault("title_edited", bool(clip.get("text_edited")))
    clip.setdefault("description_edited", bool(clip.get("text_edited")))
    if "title" in changed:
        clip["title_edited"] = True
    if "description" in changed:
        clip["description_edited"] = True
    clip["text_edited"] = bool(clip.get("title_edited") or clip.get("description_edited"))


def _body(text) -> str:
    """A post description without its hashtags, so adding or rebuilding the tag line is not mistaken for a person
    rewriting the description."""
    s = re.sub(r"(?m)^\s*(?:#\w+\s*)+$", "", str(text or ""))
    s = re.sub(r"(?:^|\s)#\w+", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _tags(v) -> list:
    raw = v if isinstance(v, list) else re.split(r"[\s,]+", str(v or ""))
    out = []
    for t in raw:
        t = re.sub(r"\W", "", str(t).lstrip("#"))[:30]
        if t and t.lower() not in [x.lower() for x in out]:
            out.append(t)
    return out[:8]


def changed_metadata(clip: dict, changes) -> set:
    """Which post-text fields a request really changes. A page may send all three boxes on every save; values that
    are the same, and a description whose only difference is its appended/rebuilt hashtag line, are not changes."""
    changes = changes if isinstance(changes, dict) else {}
    out = set()
    if "title" in changes and str(changes.get("title") or "")[:100] != str(clip.get("title") or "")[:100]:
        out.add("title")
    if "description" in changes and _body(changes.get("description")) != _body(clip.get("description")):
        out.add("description")
    if "hashtags" in changes and _tags(changes.get("hashtags")) != _tags(clip.get("hashtags")):
        out.add("hashtags")
    return out


def _field_state(text: str, lang: str, known_wrong: bool) -> str:
    state = language_state(text, lang)
    return "wrong" if state == "wrong" or (state == "unknown" and known_wrong) else state


def _meta_issues(clip: dict, lang: str, known_wrong=()) -> list:
    """The post-text fields that do not pass the target language. A field known wrong earlier stays wrong while the
    check cannot tell; only positive evidence in the target language clears it."""
    issues = []
    if normalize(lang) in (AUTO, INHERIT):
        return issues
    known = set(known_wrong or ())
    for field, label in (("title", "the title"), ("description", "the description")):
        text = str(clip.get(field) or "")
        if text.strip() and _field_state(text, lang, label in known) == "wrong":
            issues.append(label)
    return issues


def verify_clip(clip: dict, langs: dict, caption_words=None) -> dict:
    """Check the text of a finished clip against the languages picked, and remember the answer on the clip.

    Automatic publishing reads this: an explicit language that came back wrong is held, never posted quietly.
    Text a person typed themselves is protected from being replaced, but it is still checked: ownership is not a
    language-check bypass, and a field already known wrong is not cleared by an inconclusive later check."""
    prev = clip.get("lang_check") or {}
    known = set(prev.get("issues") or ())
    issues = []
    hook_lang = normalize(langs.get("hook_lang"))
    if hook_lang not in (AUTO, INHERIT) and clip.get("hook"):
        if _field_state(clip.get("hook"), hook_lang, "the heading" in known) == "wrong":
            issues.append("the heading")
    meta = normalize(langs.get("metadata_lang"))
    if meta not in (AUTO, INHERIT):
        issues += _meta_issues(clip, meta, known)
    cap = normalize(langs.get("cap_lang"))
    if caption_words and cap not in (AUTO, INHERIT):
        status = clip.get("caption_status") or {}
        if status.get("ok") is False:
            issues.append("the captions")
        elif status.get("ok") is not True:
            state = _field_state(" ".join(str(w.get("w") or "") for w in caption_words), cap, "the captions" in known)
            if state == "wrong":
                issues.append("the captions")
    result = {"ok": not issues, "why": ", ".join(issues), "issues": issues}
    clip["out_lang"] = {k: normalize(langs.get(k)) or AUTO for k in FIELDS}
    if result["ok"]:
        clip.pop("post_held", None)
        clip.pop("post_held_why", None)
    if any(normalize(langs.get(k)) not in (AUTO, INHERIT) for k in FIELDS) or issues:
        clip["lang_check"] = result
    else:
        clip.pop("lang_check", None)
    return result


def verify_metadata(clip: dict, langs: dict = None) -> dict:
    """The same check for the post text alone, after a person saved a new title, description or hashtags. Problems
    found earlier with the captions or heading stay; a title/description known wrong stays wrong until the text
    positively reads as the target language."""
    langs = langs or clip.get("out_lang") or for_job({})
    meta = normalize(langs.get("metadata_lang"))
    prev = clip.get("lang_check") or {}
    keep = ("the title", "the description", "the title and description")
    issues = [x for x in (prev.get("issues") or []) if x not in keep]
    issues += _meta_issues(clip, meta, prev.get("issues") or ())
    result = {"ok": not issues, "why": ", ".join(issues), "issues": issues}
    if issues or normalize(meta) not in (AUTO, INHERIT) or prev:
        clip["lang_check"] = result
    else:
        clip.pop("lang_check", None)
    if result["ok"]:
        clip.pop("post_held", None)
        clip.pop("post_held_why", None)
    return result


def align_highlights(captions, highlights) -> list:
    """Highlight words drawn in colour must be words that are really on screen. After a caption translation the
    words the AI picked may no longer exist; then a few of the longest words of the drawn captions are used instead."""
    words = [str(w.get("w") or "") for w in (captions or []) if str(w.get("w") or "").strip()]
    if not words:
        return list(highlights or [])
    key = lambda s: re.sub(r"[^\w]", "", str(s).lower())  # noqa: E731
    shown = {}
    for w in words:
        shown.setdefault(key(w), w)
    out, seen = [], set()
    for h in highlights or []:
        for part in str(h or "").split():
            k = key(part)
            if k and k in shown and k not in seen:
                out.append(shown[k])
                seen.add(k)
    if out:
        out.sort(key=lambda x: words.index(x))
        return out[:6]
    for w in sorted(words, key=lambda x: (-len(key(x)), words.index(x))):
        k = key(w)
        if len(k) >= 4 and k not in seen and k not in _STOP["en"]:
            out.append(w)
            seen.add(k)
        if len(out) >= 5:
            break
    out.sort(key=lambda x: words.index(x))
    return out[:6]
