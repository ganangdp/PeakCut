"""Talking to the AI service. You bring your own key, and choose the service and model in the dashboard
(the AI page) or in .env. What is saved from the dashboard is kept in ai.json in the data folder and wins.
Each service has its own saved key/model/address; only the active service is used for calls.

    PEAKCUT_AI_PROVIDER   gemini | openai | xai | groq | openrouter | anthropic | ollama | custom
    PEAKCUT_AI_MODELS     one or more model ids, comma separated, tried in this order
    PEAKCUT_AI_KEY        your key (or PEAKCUT_AI_KEY_FILE, a file holding it)
    PEAKCUT_AI_BASE_URL   only for "custom" (any service that speaks the OpenAI chat format), or to override

Every service is asked for the same thing: JSON that follows a small schema. Gemini takes the schema directly.
The others are told the schema in the prompt and asked for a JSON object, which works with any chat model.

One picture can also be shown (`see`), which is how the webcam is looked for on a gaming stream. A model that
cannot look at pictures answers with something else, and that is simply taken as "it did not look".

Gemini can also listen to sound (`hear`, `word_times`): a decided clip then gets its exact cut and its captions from
the audio itself. Every other service returns None there, and the local speech-to-text result is used as it is.
These optional .env settings only apply while the service is the one .env names:
    PEAKCUT_AI_AUDIO_MODELS   models that listen (default: the usual models)
    PEAKCUT_AI_FIX_MODELS     cheaper models for proofreading captions (default: the usual models)
    PEAKCUT_AI_FIX_THINKING   Gemini thinking budget (a number) or level (a word) for those
    PEAKCUT_AI_TIMING_MODEL   Gemini speech-to-text model that times every word in any language (off when empty)"""
import base64
import contextlib
import contextvars
import hashlib
import json
import os
import re
import tempfile
import threading
from pathlib import Path

import httpx

from . import config

# name -> (label shown on the pages, address, how it is spoken to, where to get a key, an example model id)
PROVIDERS = {
    "gemini": ("Gemini", "https://generativelanguage.googleapis.com/v1beta/models", "gemini", "https://aistudio.google.com/apikey", "gemini-2.5-flash"),
    "openai": ("OpenAI", "https://api.openai.com/v1", "openai", "https://platform.openai.com/api-keys", "gpt-4o-mini"),
    "xai": ("Grok", "https://api.x.ai/v1", "openai", "https://console.x.ai", "grok-4"),
    "groq": ("Groq", "https://api.groq.com/openai/v1", "openai", "https://console.groq.com/keys", "llama-3.3-70b-versatile"),
    "openrouter": ("OpenRouter", "https://openrouter.ai/api/v1", "openai", "https://openrouter.ai/keys", "google/gemini-2.5-flash"),
    "anthropic": ("Claude", "https://api.anthropic.com/v1", "anthropic", "https://console.anthropic.com", ""),
    "deepseek": ("DeepSeek", "https://api.deepseek.com/v1", "openai", "https://platform.deepseek.com/api_keys", "deepseek-chat"),
    "mistral": ("Mistral", "https://api.mistral.ai/v1", "openai", "https://console.mistral.ai/api-keys", "mistral-small-latest"),
    "together": ("Together AI", "https://api.together.xyz/v1", "openai", "https://api.together.ai/settings/api-keys", ""),
    "fireworks": ("Fireworks AI", "https://api.fireworks.ai/inference/v1", "openai", "https://fireworks.ai/account/api-keys", ""),
    "cerebras": ("Cerebras", "https://api.cerebras.ai/v1", "openai", "https://cloud.cerebras.ai", ""),
    "nvidia": ("NVIDIA", "https://integrate.api.nvidia.com/v1", "openai", "https://build.nvidia.com", ""),
    "moonshot": ("Moonshot (Kimi)", "https://api.moonshot.ai/v1", "openai", "https://platform.moonshot.ai/console/api-keys", ""),
    "qwen": ("Qwen (Alibaba)", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "openai", "https://bailian.console.alibabacloud.com", "qwen-plus"),
    "lmstudio": ("LM Studio (on this machine)", "http://127.0.0.1:1234/v1", "openai", "https://lmstudio.ai", ""),
    "ollama": ("Ollama (on this machine)", "http://127.0.0.1:11434/v1", "openai", "https://ollama.com", "llama3.1"),
    "custom": ("Custom (OpenAI-compatible)", "", "openai", "", ""),
}
ALIASES = {"google": "gemini", "grok": "xai", "claude": "anthropic", "local": "ollama"}
NO_KEY = {"ollama", "lmstudio", "custom"}       # a model running on your own machine needs no key

# How much a model may say about one picture. The answer itself is one short line ("CAM x=..% y=..%"), so
# the room here is for a model that thinks before it answers: a thinking model can spend a few hundred
# tokens working out what it is looking at, and a limit set just above the visible answer cuts the answer
# off entirely, leaving no text at all for the caller to read.
SEE_TOKENS = 3000

# ---------------------------------------------------------------- the settings in use
_lock = threading.Lock()
_saved = {"at": None, "data": {}}


def _file():
    return config.DATA_DIR / "ai.json"


def _from_dashboard() -> dict:
    """The raw ai.json content, read again only when the file changes."""
    f = _file()
    try:
        at = f.stat().st_mtime_ns
    except OSError:
        at = 0
    if _saved["at"] != at:
        try:
            data = json.loads(f.read_text(encoding="utf-8")) if at else {}
        except (OSError, ValueError):
            data = {}
        _saved.update(at=at, data=data if isinstance(data, dict) else {})
    return _saved["data"]


def _norm_provider(v) -> str:
    p = str(v or "").strip().lower()
    return ALIASES.get(p, p)


def _endpoint(provider_id: str, base: str = "") -> str:
    """The address a request would really go to, for tying a saved secret to the endpoint it was given for."""
    default = PROVIDERS.get(provider_id, ("", "", "", "", ""))[1]
    return (str(base or "").strip().rstrip("/") or default).rstrip("/")


def _env_key_for(provider_id: str, base: str = "") -> str:
    """The .env key only for the service and endpoint it was set for. A saved secret never makes it available
    to another service or another host."""
    if _norm_provider(config.AI_PROVIDER) != provider_id:
        return ""
    key = config.ai_key()
    if not key:
        return ""
    return key if _endpoint(provider_id, base) == _endpoint(provider_id, config.AI_BASE_URL) else ""


def _clean_record(r) -> dict:
    """One saved provider record: models, address, key (a string, "" after explicit removal, or None when the legacy
    file had no key field at all)."""
    r = r if isinstance(r, dict) else {}
    models = r.get("models")
    models = [str(m).strip()[:120] for m in models if str(m).strip()][:5] if isinstance(models, list) else []
    base = str(r.get("base_url") or "").strip().rstrip("/")[:300]
    key = None if ("key" not in r or r.get("key") is None) else str(r.get("key") or "").strip()[:400]
    return {"models": models, "base_url": base, "key": key}


def _store() -> tuple:
    """(active provider, per-provider records). A file saved by an older version has one flat record; it is read as
    that provider's record, preserving the active provider and everything in it. New files also keep the active
    fields at the top level for older readers."""
    raw = _from_dashboard()
    provs = {}
    if isinstance(raw.get("providers"), dict):
        for k, v in raw["providers"].items():
            p = _norm_provider(k)
            if p in PROVIDERS:
                provs[p] = _clean_record(v)
    active = _norm_provider(raw.get("provider"))
    if active not in PROVIDERS:
        active = ""
    if active and active not in provs and any(k in raw for k in ("models", "base_url", "key")):
        top = {"models": raw.get("models"), "base_url": raw.get("base_url")}
        if "key" in raw:
            top["key"] = raw.get("key")
        provs[active] = _clean_record(top)
    return active, provs


def _write_store(data: dict) -> None:
    """Write ai.json atomically: a random temporary file is mode 0600 before any secret is written to it."""
    f = _file()
    fd, name = tempfile.mkstemp(prefix=".ai-", suffix=".tmp", dir=str(f.parent))
    tmp = Path(name)
    try:
        os.chmod(tmp, 0o600)
        fh = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with fh:
            json.dump(data, fh)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        os.replace(tmp, f)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        os.chmod(f, 0o600)
    except OSError:
        pass
    _saved["at"] = None


def _mirror(provider_id: str, rec: dict, provs: dict) -> dict:
    """The file to write: per-provider records plus the active record at the top level for compatibility."""
    key = rec.get("key")
    return {"provider": provider_id, "models": list(rec.get("models") or []), "base_url": rec.get("base_url") or "",
            "key": key if isinstance(key, str) else "", "providers": provs}


def current() -> dict:
    """Provider, models, address and key actually used now: the active saved record, or else .env. The active
    provider is the only one used for generation."""
    active, provs = _store()
    if active and active in PROVIDERS:
        rec = provs.get(active) or {"models": [], "base_url": "", "key": ""}
        base = rec.get("base_url") or ""
        key = rec.get("key")
        if key is None:                 # legacy record with no key field: .env only for this provider and endpoint
            key = _env_key_for(active, base)
        return {"provider": active, "models": list(rec.get("models") or []), "base_url": base, "key": str(key or "")}
    p = _norm_provider(config.AI_PROVIDER)
    return {"provider": p, "models": list(config.AI_MODELS), "base_url": config.AI_BASE_URL.rstrip("/"),
            "key": config.ai_key()}


_request_cfg = contextvars.ContextVar("peakcut_ai_request", default=None)


def _cfg() -> dict:
    """The settings of the request being made, or the current dashboard settings outside a request."""
    return _request_cfg.get() or current()


@contextlib.contextmanager
def _request_scope():
    """One provider/base/key snapshot for a whole outbound request: a dashboard switch halfway through cannot
    change the address, credentials or error redaction of a request already in flight."""
    token = _request_cfg.set(current())
    try:
        yield _request_cfg.get()
    finally:
        _request_cfg.reset(token)


def provider() -> str:
    return _cfg()["provider"]


def models() -> list:
    return _cfg()["models"]


def key() -> str:
    return _cfg()["key"]


def label() -> str:
    return PROVIDERS.get(provider(), ("",))[0]


def base_url() -> str:
    c = _cfg()
    return c["base_url"] or PROVIDERS.get(c["provider"], ("", ""))[1]


def ready() -> bool:
    c = _cfg()
    return bool(c["provider"] in PROVIDERS and c["models"] and base_url() and (c["key"] or c["provider"] in NO_KEY))


def public() -> dict:
    """What the settings page may see. A full key never leaves the server: only whether a service has one and its
    last four characters, so each saved provider can be recognised on its own."""
    c = current()
    active, provs = _store()
    rows = []
    for k, v in PROVIDERS.items():
        rec = provs.get(k)
        if rec is not None:
            saved, models_, base = True, list(rec.get("models") or []), rec.get("base_url") or ""
            kv = rec.get("key")
            if kv is None:
                kv = _env_key_for(k, base)
        else:
            saved, models_, base, kv = False, [], "", _env_key_for(k, "")
        has_key = bool(kv)
        rows.append({"id": k, "label": v[0], "address": v[1], "needs_key": k not in NO_KEY, "key_url": v[3],
                     "example": v[4], "saved": saved, "has_key": has_key,
                     "key_saved": bool(rec is not None and isinstance(rec.get("key"), str) and rec.get("key")),
                     "key_hint": kv[-4:] if len(kv) >= 12 else "", "models": models_, "base_url": base})
    active_rec = provs.get(active) or {}
    return {"provider": c["provider"], "models": c["models"], "base_url": c["base_url"], "has_key": bool(c["key"]),
            "key_saved": bool(isinstance(active_rec.get("key"), str) and active_rec.get("key")),
            "key_hint": c["key"][-4:] if len(c["key"]) >= 12 else "", "ready": ready(), "label": label(),
            "saved_here": bool(active and active in provs), "providers": rows}


def save(provider_id: str, model_ids, address: str = "", new_key=None) -> dict:
    """Save the choice made in the dashboard for one provider, making it the active one. `new_key` None (or blank
    from the page) keeps that provider's already-saved key when it belongs to the same endpoint; another provider's
    key is never reused, and an empty key never replaces a saved secret. Explicit removal is remove_key()."""
    p = _norm_provider(provider_id)
    if p not in PROVIDERS:
        raise ValueError("Choose one of the AI services in the list.")
    if isinstance(model_ids, str):
        model_ids = model_ids.split(",")
    ms = [str(m).strip()[:120] for m in (model_ids or []) if str(m).strip()][:5]
    if not ms:
        raise ValueError("Enter the model to use.")
    if any(not re.fullmatch(r"[\w.\-:/@]+", m) for m in ms):
        raise ValueError("A model id has letters, digits and . - : / only.")
    address = str(address or "").strip().rstrip("/")[:300]
    if address and not re.fullmatch(r"https?://[^\s]+", address):
        raise ValueError("The address has to start with http:// or https://")
    if p == "custom" and not address:
        raise ValueError("A custom service needs an address, for example http://127.0.0.1:1234/v1")
    if new_key is not None and not str(new_key).strip():
        new_key = None                  # blank means "keep the saved key"; removal is remove_key()
    with _lock:
        active, provs = _store()
        old = provs.get(p)
        old_key = old.get("key") if old is not None else None
        same_endpoint = old is not None and _endpoint(p, old.get("base_url") or "") == _endpoint(p, address)
        if new_key is not None:
            k = str(new_key).strip()[:400]
            if not k and p not in NO_KEY:
                raise ValueError("Paste the key for this service.")
            key_value = k
        elif p in NO_KEY:
            key_value = old_key if same_endpoint and old_key is not None else ""
        elif old is not None and same_endpoint:
            if old_key is None:
                if not _env_key_for(p, address):
                    raise ValueError("Paste the key for this service.")
                key_value = None
            elif not old_key:
                raise ValueError("Paste the key for this service.")
            else:
                key_value = old_key
        else:
            if _env_key_for(p, address):
                key_value = None
            else:
                raise ValueError("Paste the key for this service.")
        provs[p] = {"models": ms, "base_url": address, "key": key_value}
        _write_store(_mirror(p, provs[p], provs))
    return public()


def remove_key(provider_id=None) -> dict:
    """Forget the key for one provider only (the selected one, or the active one). The provider's model and address
    stay. An empty key is kept in the record, so .env and old fields cannot bring the removed key back."""
    with _lock:
        active, provs = _store()
        p = _norm_provider(provider_id) if provider_id is not None else (active or _norm_provider(config.AI_PROVIDER))
        if p not in PROVIDERS:
            raise ValueError("Choose one of the AI services in the list.")
        if not active and p == _norm_provider(config.AI_PROVIDER):
            active = p
        old = provs.get(p)
        if old is None:
            if p == active:
                c = current()
                old = {"models": list(c["models"]), "base_url": c["base_url"], "key": ""}
            else:
                old = {"models": [], "base_url": "", "key": ""}
        rec = {**old, "key": ""}
        provs[p] = rec
        if active:
            arec = provs.get(active) or rec
            _write_store(_mirror(active, arec, provs))
        else:
            _write_store({"provider": "", "models": [], "base_url": "", "key": "", "providers": provs})
    _checked.clear()
    clear_problem()
    return public()


def list_models(provider_id=None, address=None, with_key=None) -> list:
    """The model ids a service offers, so the settings page can show a list to pick from. A saved key is only used
    for its own provider and endpoint; a different address needs the key typed again."""
    active, provs = _store()
    c = current()
    p = _norm_provider(provider_id if provider_id is not None else c["provider"])
    if p not in PROVIDERS:
        raise ValueError("Choose one of the AI services in the list.")
    rec = provs.get(p)
    saved_base = (rec.get("base_url") or "") if rec is not None else ""
    addr = str(address or "").strip().rstrip("/")[:300]
    base = _endpoint(p, addr or saved_base)
    if not base:
        raise ValueError("Enter the service's address first.")
    wanted = str(with_key or "").strip()[:400]
    if wanted:
        k = wanted
    elif rec is not None and rec.get("key") is not None:
        k = (rec.get("key") or "") if _endpoint(p, saved_base) == base else ""
    else:
        k = _env_key_for(p, base)
    if p not in NO_KEY and not k:
        raise ValueError("Paste the key for this service.")
    how = PROVIDERS[p][2]
    if how == "gemini":
        r = httpx.get(base, params={"pageSize": 200}, headers={"x-goog-api-key": k}, timeout=10)
    elif how == "anthropic":
        r = httpx.get(f"{base}/models", params={"limit": 200}, headers={"x-api-key": k, "anthropic-version": "2023-06-01"}, timeout=20)
    else:
        r = httpx.get(f"{base}/models", headers={"Authorization": f"Bearer {k}"} if k else {}, timeout=20)
    if r.status_code != 200:
        raise AIError(f"HTTP {r.status_code} {r.text[:200].replace(k or chr(0), '<key>')}")
    data = r.json()
    if how == "gemini":
        found = []
        for m in data.get("models", []):
            if "generateContent" not in (m.get("supportedGenerationMethods") or []):
                continue
            mid = m.get("name", "").split("/")[-1]
            low_id = mid.lower()
            if mid and low_id != "aqa" and not any(t in low_id for t in ("-tts", "-image", "imagen-", "veo-", "lyria-", "embedding")):
                found.append(mid)
    else:
        rows = data if isinstance(data, list) else data.get("data", [])
        found = [m.get("id", "") for m in rows if isinstance(m, dict)]
    found = sorted({m for m in found if m and _writes_text(m)}, key=_rank)[:400]
    return _usable(found, base, k) if how == "gemini" and k else found


_checked: dict = {}          # (address, key) -> (when, the models that answered), so a page visit doesn't ask again
CHECK_FOR = 3600
CHECK_WAIT = 6              # seconds the page waits for the models to answer


def _usable(found: list, base: str, k: str) -> list:
    """Google lists models a key can't use (retired ones such as the 2.5 family for newer keys, paid-only ones,
    ones for another kind of request). Each is asked for a single word, and only those that answer, or are just
    busy for the moment, are offered."""
    import time
    from concurrent.futures import ThreadPoolExecutor, wait
    mark = (base, hashlib.sha256(k.encode()).hexdigest())
    had = _checked.get(mark)
    if had and time.time() - had[0] < CHECK_FOR:
        return had[1]

    def ask(m):
        try:
            r = httpx.post(f"{base}/{_gem(m)}:generateContent", headers={"x-goog-api-key": k}, timeout=CHECK_WAIT,
                           json={"contents": [{"parts": [{"text": "ok"}]}], "generationConfig": {"maxOutputTokens": 1}})
            return r.status_code
        except httpx.HTTPError:
            return 0                        # slow to answer: not proof that it can't be used

    pool = ThreadPoolExecutor(32)
    asked = [pool.submit(ask, m) for m in found[:60]]
    done = wait(asked, timeout=CHECK_WAIT).done
    pool.shutdown(wait=False, cancel_futures=True)          # stragglers are not waited for
    codes = [f.result() if f in done else 0 for f in asked]
    good = [m for m, c in zip(found, codes) if c == 200]
    busy = [m for m, c in zip(found, codes) if c == 0 or c >= 500]
    if not good and not busy and 429 in codes:
        raise AIError("HTTP 429 The key has hit its limit for now.")
    out = good + busy
    _checked[mark] = (time.time(), out)
    return out


# Models a service lists that cannot write the text PeakCut asks for: speech, pictures, video, embeddings, safety
# checks and the like. They are left out of the list so nobody picks one by mistake.
_NOT_TEXT = ("whisper", "tts", "transcribe", "speech", "audio", "realtime", "dall-e", "image", "imagen", "veo-", "sora",
             "lyria", "banana", "robotics", "embed", "moderation", "guard", "rerank", "babbage", "davinci", "-search", "computer-use", "aqa")


def _writes_text(model_id: str) -> bool:
    low = model_id.lower()
    return not any(t in low for t in _NOT_TEXT)


def _rank(model_id: str):
    """The order models are offered in: finished models before previews and experiments, the fast and inexpensive
    kinds first (what PeakCut needs), and newer versions before older ones."""
    low = model_id.lower()
    parts = set(re.split(r"[-_/:.@\s]+", low))             # whole name parts: "gemini" must not count as "mini"
    unfinished = bool(parts & {"preview", "exp", "experimental", "beta", "alpha"})
    cheap = 0 if "flash-lite" in low or parts & {"mini", "haiku", "nano", "small", "instant", "lite", "8b"} else \
        1 if parts & {"flash", "fast", "turbo"} else 2
    nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", low)[:2]] or [0.0]
    return (unfinished, cheap, [-n for n in nums], low)


def recommended(found: list) -> str:
    """The model to suggest from a service's list: the first one in the order above."""
    return found[0] if found else ""


def test() -> dict:
    """One tiny request with the settings in use, to prove the key, the address and the model all work."""
    ms = models()
    if not ready():
        raise ValueError("Save a service, a model and a key first.")
    import time
    for attempt in (1, 2):
        try:
            out, sent, wrote = call(ms[0], 'Answer with a JSON array that holds the single string "ok".', {"type": "ARRAY", "items": {"type": "STRING"}})
            break
        except Exception as e:
            if is_busy(e):
                if attempt == 1:
                    time.sleep(2)
                    continue
                clear_problem()                 # the service answered: the key is fine, the model is just busy
                return {"ok": True, "busy": True, "model": ms[0], "tokens": 0, "answer": ""}
            note_problem(e)                     # the warning on the pages says why
            raise
    clear_problem()
    return {"ok": True, "model": ms[0], "tokens": sent + wrote, "answer": str(out)[:80]}


class AIError(RuntimeError):
    """A failed AI call. `wait` is how many seconds the service asked us to wait before trying again, when it
    said so (a Retry-After header, or Gemini's retryDelay)."""
    def __init__(self, message, wait=None, daily=False):
        super().__init__(message)
        self.wait = wait
        self.daily = daily        # the limit is for the whole day, so waiting a minute won't help


class Unreadable(AIError):
    """The AI answered (and the service counts its tokens), but the answer can't be used: cut off, blocked, broken."""
    def __init__(self, message, sent=0, wrote=0):
        super().__init__(message)
        self.sent, self.wrote = sent, wrote


problem = {"text": "", "at": 0.0}       # why the AI last failed, for the dashboard; cleared when it answers again


class Busy(RuntimeError):
    """The AI on this machine was answering other live streams the whole time this one waited. Not a fault: that
    check is skipped, so it does not raise the warning on the dashboard."""


# Ollama answers only as many questions at once as it has slots. Sending more just makes them wait inside Ollama
# until the live timeout cuts them off, and each of those looked like "couldn't reach Ollama". So a live question
# waits for a slot here, and one that cannot get a slot in time is skipped instead of failing.
_local_gate = threading.BoundedSemaphore(config.LOCAL_AI_SLOTS)


def is_busy(e) -> bool:
    """The service itself is overloaded or down for the moment (HTTP 5xx): the key and the setup are fine."""
    return bool(re.search(r"\bHTTP 5\d\d\b", str(e)))


def explain(e, about: str = "") -> str:
    """What went wrong with an AI call, in words the owner can act on."""
    if isinstance(e, Busy):
        return ""
    text, low = str(e), str(e).lower()
    who = ALIASES.get(about, about) if about else getattr(e, "provider_id", None) or provider()  # the service being asked about
    service = PROVIDERS.get(who, ("The AI service",))[0]
    if who == "ollama" and isinstance(e, httpx.ReadTimeout):
        # Ollama was reached and started answering: it is running, just too slow for the work given to it
        return ("Ollama is running but answers too slowly for this many recordings at once. Record fewer streams, "
                "pick a smaller model on the AI page, or allow a longer wait (PEAKCUT_LIVE_AI_TIMEOUT).")
    name = getattr(e, "model", None) or (models() or ["?"])[0]
    m = re.match(r"HTTP (\d{3})\b", text)
    status = m.group(1) if m else ""
    if is_busy(e):
        return f"{service} is very busy right now. Try again in a minute, or pick another model."
    if status in ("401", "403") or "api key" in low or "api_key" in low or "unauthorized" in low or "permission" in low:
        return f"{service} refused the key. Paste a working key on the AI page."
    # A complaint about one request setting ("`temperature` is deprecated for this model") is not a retired model.
    refused_setting = bool(re.search(r"\b(temperature|top_p|top_k|max_tokens|stop_sequences|response_format|tool_choice|"
                                     r"frequency_penalty|presence_penalty|thinking)\b", low))
    if not refused_setting and ("no longer available" in low or "deprecated" in low or "retired" in low or "discontinued" in low):
        return f"{service} has retired \"{name}\" (or it isn't available to new keys). Open the AI page, press Find models and pick a newer model."
    # Only a 404 that is about a model says the model is unknown. A 400 like "API key not found" or a stray
    # "404" inside some other message must not be reported as an unknown model.
    if (status == "404" and "model" in low) or (not status and ("404" in text or "not found" in low or "does not exist" in low or "unknown model" in low or "not_found" in low)) \
            or (status and "is not found for api version" in low):
        return f"{service} doesn't know the model \"{name}\". Open the AI page, press Find models and pick one from the list."
    if "429" in text or "quota" in low or "rate limit" in low or "exhausted" in low:
        return f"{service} says the key has hit its limit or has no credit left. Check the account with {service}, or try again later."
    if "connect" in low or "timed out" in low or "timeout" in low or "getaddrinfo" in low or "refused" in low or "nodename" in low or "servname" in low or "nameresolutionerror" in low or "name resolution" in low:
        return f"PeakCut couldn't reach {service}. Check the internet connection" + (" and that Ollama is running." if who == "ollama" else ".")
    return ""


def note_problem(e):
    import time
    why = explain(e)
    if why:
        problem.update(text=why, at=time.time())


def clear_problem():
    problem.update(text="", at=0.0)


def asked_wait(r) -> float | None:
    """How long the service asked us to wait, in seconds, or None when it didn't say."""
    try:
        v = (r.headers.get("retry-after") or "").strip()
        if v:
            return max(0.0, float(v))
    except (ValueError, AttributeError):
        pass
    m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', getattr(r, "text", "") or "")
    return float(m.group(1)) if m else None


def _fail(r, model):
    c = _cfg()
    text = r.text[:300].replace(c["key"] or "\0", "<key>")
    limited = r.status_code in (429, 503)
    err = AIError(f"HTTP {r.status_code} {text}", wait=asked_wait(r) if limited else None,
                  daily=limited and bool(re.search(r"PerDay|per day|daily", r.text or "", re.I)))
    err.provider_id, err.model = c["provider"], model
    raise err


# ---------------------------------------------------------------- the schema, said in words for chat models
def _json_schema(s):
    """Gemini's schema spelling (ARRAY, OBJECT...) as ordinary JSON Schema."""
    if isinstance(s, dict):
        return {k: (v.lower() if k == "type" and isinstance(v, str) else _json_schema(v)) for k, v in s.items()}
    if isinstance(s, list):
        return [_json_schema(x) for x in s]
    return s


def _wrapped(prompt, schema):
    return (prompt + "\n\nAnswer with JSON only, no other text and no code fences: one object with a single key "
            "\"items\", whose value follows this JSON Schema:\n" + json.dumps(_json_schema(schema)))


def _json_chunks(text: str):
    """Every balanced {...} or [...] in the text, in the order they appear."""
    out, depth, start, in_str, esc = [], 0, None, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            if depth == 0:
                start = i
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0 and start is not None:
                out.append(text[start:i + 1])
                start = None
            elif depth < 0:
                depth = 0
    return out


def _parse(text):
    """The JSON in an answer, even if the model wrapped it in a code fence or a sentence.

    A model that is not careful sometimes puts a sentence in front of the JSON,
    or a second object after it, or forgets a comma. The JSON is looked for
    inside the answer rather than demanded of it."""
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    out = None
    try:
        out = json.loads(text)
    except ValueError:
        for chunk in _json_chunks(text):
            try:
                out = json.loads(chunk)
                break
            except ValueError:
                continue
        if out is None:
            m = re.search(r"[\[{].*[\]}]", text, re.S)
            if not m:
                raise AIError("The AI did not answer with JSON.")
            try:
                out = json.loads(m.group(0))
            except ValueError:
                raise AIError("The AI did not answer with JSON.")
    if isinstance(out, dict) and "items" in out:
        out = out["items"]
    return out


# ---------------------------------------------------------------- one call
def call(model: str, prompt: str, schema: dict, timeout: float | None = None, temperature: float = 0.4,
         images=None, thinking: str = ""):
    """Ask one model. Returns (the parsed JSON answer, tokens sent, tokens written back).

    `timeout` is how long one answer may take. A live stream passes a short one, because a slow
    answer must not stop the recording. `images`: pictures shown with the question, as (bytes, type) pairs,
    for the models that can look at them. `thinking` is only understood by Gemini (a number is a thinking
    budget, a word a thinking level) and is left out for every other service."""
    with _request_scope():
        how = PROVIDERS[provider()][2]
        if how == "gemini":
            return _gemini(model, prompt, schema, timeout, temperature, images=images, thinking=thinking)
        return {"openai": _openai, "anthropic": _anthropic}[how](model, prompt, schema, timeout, temperature, images=images)


# ---------------------------------------------------------------- Gemini only: hearing sound
# Gemini can listen to a stretch of audio: that is how a decided clip gets its exact cut and its captions from the
# sound itself, and how words in languages the local speech model doesn't know get their exact times. The other
# services can't, so these return None for them and the local transcript is used as it is.
def _env_list(name: str) -> list:
    return [m.strip() for m in os.environ.get(name, "").split(",") if m.strip()]


def _env_is_current() -> bool:
    """The extra model settings in .env belong to the service .env names. Once another one is picked in the
    dashboard, they no longer apply."""
    p = str(config.AI_PROVIDER or "").strip().lower()
    return provider() == ALIASES.get(p, p)


def can_hear() -> bool:
    """Can the AI in use listen to audio? Only Gemini can."""
    return ready() and provider() == "gemini"


def audio_models() -> list:
    """The models that listen (PEAKCUT_AI_AUDIO_MODELS), else the usual ones. Empty when the service can't hear."""
    if not can_hear():
        return []
    return (_env_list("PEAKCUT_AI_AUDIO_MODELS") if _env_is_current() else []) or models()


def fix_models() -> list:
    """The models for small, simple jobs like proofreading captions (PEAKCUT_AI_FIX_MODELS), else the usual ones."""
    return (_env_list("PEAKCUT_AI_FIX_MODELS") if _env_is_current() else []) or models()


def fix_thinking() -> str:
    """How much a Gemini model thinks on those small jobs (PEAKCUT_AI_FIX_THINKING); nothing for other services."""
    return os.environ.get("PEAKCUT_AI_FIX_THINKING", "").strip() if provider() == "gemini" and _env_is_current() else ""


def timing_model() -> str:
    """Gemini's speech-to-text model that times each word in any language (PEAKCUT_AI_TIMING_MODEL), or ""."""
    return os.environ.get("PEAKCUT_AI_TIMING_MODEL", "").strip() if can_hear() and _env_is_current() else ""


def hear(model: str, prompt: str, audio: tuple, schema: dict, timeout: float | None = None, temperature: float = 0.4):
    """Ask a Gemini model about a stretch of sound (bytes, type): (answer, tokens sent, tokens written), or None
    when the service in use can't listen."""
    with _request_scope():
        if not can_hear() or not audio:
            return None
        return _gemini(model, prompt, schema, timeout, temperature, audio=audio)


def word_times(audio: tuple, lang: str = "", timeout: float = 180):
    """Each word said in this sound with its start and end, from Gemini's speech-to-text model: ([{"w", "s", "e"}],
    tokens sent, tokens written), or None when there is no such model in use."""
    with _request_scope():
        model = timing_model()
        if not model or not audio:
            return None
        tc = {"mode": {"type": "verbatim", "timestamp_granularities": ["word"]}}
        if re.fullmatch(r"[a-z]{2,3}(-[A-Za-z]{2})?", lang or ""):
            tc["language_codes"] = [lang]
        body = {"model": "models/" + _gem(model), "generation_config": {"transcription_config": tc},
                "input": [{"type": "audio", "data": base64.b64encode(audio[0]).decode(), "mime_type": audio[1]}]}
        url = os.environ.get("PEAKCUT_AI_INTERACTIONS", "").strip() or base_url().rsplit("/models", 1)[0] + "/interactions"
        r = httpx.post(url, json=body, headers={"x-goog-api-key": key()}, timeout=timeout)
        if r.status_code != 200:
            _fail(r, model)
        data = r.json()
        u = data.get("usage") or {}
        sent = int(u.get("total_input_tokens") or 0)
        wrote = int(u.get("total_output_tokens") or 0) + int(u.get("total_thought_tokens") or 0)
        num = lambda v: float(str(v or "0").rstrip("s") or 0)                                   # noqa: E731
        found = [{"w": re.sub(r"[\x00-\x1f\x7f]+", " ", str(a.get("text") or "")).strip()[:60],
                  "s": round(num(a.get("start_offset")), 2), "e": round(num(a.get("end_offset")), 2)}
                 for step in data.get("steps") or [] for part in step.get("content") or [] for a in part.get("annotations") or []
                 if a.get("type") == "word_info" and str(a.get("text") or "").strip()]
        return found, sent, wrote


def _gemini_text(data):
    """The text in a Gemini answer, or "" when the model answered without any: a safety block, or an
    answer cut off before it began, leaves no candidates, no content, or no parts."""
    cands = data.get("candidates") or []
    if not cands:
        return ""
    parts = (cands[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts)


def see(prompt: str, image: bytes, timeout: float | None = None) -> tuple[str, int, int]:
    """Ask one model about one picture: (the answer as text, tokens in, tokens out).

    Nothing is broken by a service that cannot look at pictures, or a model that is only text: the answer
    comes back empty, or says something the caller does not understand, and the caller carries on without
    it. The picture is a JPEG, passed as base64 inside the ordinary message."""
    with _request_scope():
        return _see(prompt, image, timeout)


def _see(prompt: str, image: bytes, timeout: float | None = None) -> tuple[str, int, int]:
    if not ready() or not image or not models():
        return "", 0, 0
    model = models()[0]
    b64 = base64.b64encode(image).decode()
    how = PROVIDERS[provider()][2]
    if how == "gemini":
        body = {"contents": [{"role": "user", "parts": [
            {"text": prompt},
            {"inline_data": {"mimeType": "image/jpeg", "data": b64}}]}]}
        r = httpx.post(f"{base_url()}/{_gem(model)}:generateContent", json=body,
                       headers={"x-goog-api-key": key()}, timeout=timeout or 120)
        if r.status_code != 200:
            _fail(r, model)
        data = r.json()
        text = _gemini_text(data)
        u = data.get("usageMetadata", {})
        sent = int(u.get("promptTokenCount") or 0)
        return text, sent, max(0, int(u.get("totalTokenCount") or 0) - sent)
    if how == "anthropic":
        body = {"model": model, "max_tokens": SEE_TOKENS, "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}},
            {"type": "text", "text": prompt}]}]}
        r = httpx.post(f"{base_url()}/messages", json=body, timeout=timeout or 120,
                       headers={"x-api-key": key(), "anthropic-version": "2023-06-01"})
        if r.status_code != 200:
            _fail(r, model)
        data = r.json()
        text = "".join(p.get("text", "") for p in data.get("content") or [] if p.get("type") == "text")
        u = data.get("usage") or {}
        return text, int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
    headers = {"Authorization": f"Bearer {key()}"} if key() else {}
    body = {"model": model, "stream": False, "messages": [{"role": "user", "content": [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}}]}]}
    r = httpx.post(f"{base_url()}/chat/completions", json=body, headers=headers, timeout=timeout or 120)
    if r.status_code != 200:
        _fail(r, model)
    data = _openai_body(r)
    choices = data.get("choices") or []
    text = ((choices[0].get("message") or {}).get("content") or "") if choices else ""
    u = data.get("usage") or {}
    return text, int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)


def _gem(model: str) -> str:
    """Gemini names models "models/gemini-2.5-flash"; the address already ends in /models, so only the bare id is used."""
    return model.removeprefix("models/")


def _media_parts(images=None, audio=None) -> list:
    """Pictures and sound as Gemini parts, in order, before the words."""
    parts = [{"inlineData": {"mimeType": typ, "data": base64.b64encode(raw).decode()}} for raw, typ in (images or [])]
    if audio:
        parts.append({"inlineData": {"mimeType": audio[1], "data": base64.b64encode(audio[0]).decode()}})
    return parts


def _gemini(model, prompt, schema, timeout=None, temperature=0.4, images=None, audio=None, thinking=""):
    url = f"{base_url()}/{_gem(model)}:generateContent"
    headers = {"x-goog-api-key": key()}
    media = _media_parts(images, audio)
    gen = {"temperature": temperature, "responseMimeType": "application/json", "responseSchema": schema}
    if thinking:                   # a number is a thinking budget (older models), a word a thinking level (newer ones)
        gen["thinkingConfig"] = {"thinkingBudget": int(thinking)} if str(thinking).isdigit() else {"thinkingLevel": str(thinking)}
    body = {"contents": [{"role": "user", "parts": media + [{"text": prompt}]}], "generationConfig": gen}
    r = httpx.post(url, json=body, headers=headers, timeout=timeout or 120)
    used_plain = False
    if r.status_code in (400, 422) and "api key" not in r.text.lower() and "api_key" not in r.text.lower():
        # Models like Gemma in the Gemini list support generateContent without responseSchema.
        plain = {"contents": [{"role": "user", "parts": media + [{"text": _wrapped(prompt, schema)}]}]}
        r = httpx.post(url, json=plain, headers=headers, timeout=timeout or 120)
        used_plain = True
    if r.status_code != 200:
        _fail(r, model)
    data = r.json()
    u = data.get("usageMetadata", {})
    sent = int(u.get("promptTokenCount") or 0)
    wrote = max(0, int(u.get("totalTokenCount") or 0) - sent)    # the answer, and any thinking counted with it
    try:
        text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
        parsed = _parse(text) if used_plain else json.loads(text)
    except (KeyError, IndexError, TypeError, ValueError, AIError) as e:
        raise Unreadable("The AI's answer could not be read.", sent, wrote) from e
    return parsed, sent, wrote


def _openai_body(r):
    """The answer, whether the service sent plain JSON or an event stream.

    Some OpenAI-compatible servers answer with a stream of events unless the
    request says otherwise, so the answer is read from whichever shape arrived.
    A model that answers with a tool call instead of a message leaves the JSON in
    the call's arguments, so that is used too."""
    try:
        data = r.json()
    except ValueError:
        data = _from_events(r.text)
    for ch in data.get("choices") or []:
        msg = ch.get("message") or {}
        if (msg.get("content") or "").strip():
            continue
        for call in msg.get("tool_calls") or []:
            args = (call.get("function") or {}).get("arguments")
            if args:
                msg["content"] = args
                break
    return data


def _from_events(text: str) -> dict:
    """Read an answer out of a server-sent event stream."""
    parts, usage, calls = [], {}, {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        chunk = line[5:].strip()
        if not chunk or chunk == "[DONE]":
            continue
        try:
            d = json.loads(chunk)
        except ValueError:
            continue
        usage = d.get("usage") or usage
        for ch in d.get("choices") or []:
            for piece in ((ch.get("message") or {}), (ch.get("delta") or {})):
                if piece.get("content"):
                    parts.append(piece["content"])
                for call in piece.get("tool_calls") or []:
                    i = call.get("index", 0)
                    calls[i] = calls.get(i, "") + ((call.get("function") or {}).get("arguments") or "")
    message = {"content": "".join(parts)}
    if not message["content"] and calls:
        message["content"] = "".join(calls.values())
    return {"choices": [{"message": message}], "usage": usage}


def _openai(model, prompt, schema, timeout=None, temperature=0.4, images=None):
    headers = {"Authorization": f"Bearer {key()}"} if key() else {}
    content = _wrapped(prompt, schema)
    if images:
        content = [{"type": "text", "text": content}] + [
            {"type": "image_url", "image_url": {"url": f"data:{typ};base64," + base64.b64encode(raw).decode()}} for raw, typ in images]
    body = {"model": model, "messages": [{"role": "user", "content": content}], "stream": False}
    # Most services accept these two extras; a few models refuse one of them, so they are dropped on a refusal.
    extras = [{"temperature": temperature, "response_format": {"type": "json_object"}}, {"response_format": {"type": "json_object"}}, {}]
    if provider() in LOCAL_THINKERS:
        # A model on this machine that "thinks" first (Qwen 3, DeepSeek R1...) can spend its whole answer allowance
        # thinking and send back nothing. Thinking is switched off and the answer gets plenty of room; a server that
        # refuses these settings is simply asked again without them.
        room = {"max_tokens": LOCAL_ANSWER_TOKENS, "reasoning_effort": "none", "think": False}
        extras = [{**room, **e} for e in extras[:2]] + extras
    r = None
    budget = timeout or 180
    # Only a live call (one that passes its own short timeout) waits for a slot on Ollama; an ordinary video never does.
    gated = provider() == "ollama" and timeout is not None
    if gated:
        import time
        # A question may wait for a slot only as long as still leaves the answer its usual time. Starting one with
        # less just gets it cut off half-way, and the half-answer slows every other stream while it runs.
        reserve = min(budget, config.LOCAL_AI_ANSWER_SECS)
        began = time.monotonic()
        if not _local_gate.acquire(timeout=max(budget - reserve, 0.01)):
            raise Busy("The AI on this machine was busy with other streams, so this check was skipped.")
        budget = max(budget - (time.monotonic() - began), reserve)
    try:
        for extra in extras:
            r = httpx.post(f"{base_url()}/chat/completions", json={**body, **extra}, headers=headers, timeout=budget)
            if r.status_code not in (400, 422):
                break
    finally:
        if gated:
            _local_gate.release()
    if r.status_code != 200:
        _fail(r, model)
    data = _openai_body(r)
    u = data.get("usage") or {}
    sent, wrote = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
    first = (data.get("choices") or [{}])[0]
    text = _without_thinking((first.get("message") or {}).get("content"))
    if not text:
        if first.get("finish_reason") == "length":
            raise Unreadable("The model ran out of room before it answered (it may be a model that thinks first). "
                             "Choose a model that doesn't, such as qwen2.5 or llama3.1, on the AI page.", sent, wrote)
        raise Unreadable("The model sent back an empty answer.", sent, wrote)
    return _parse(text), sent, wrote


LOCAL_THINKERS = {"ollama", "lmstudio"}
LOCAL_ANSWER_TOKENS = 8192


def _without_thinking(text) -> str:
    """The answer without a model's written-out thinking (<think>...</think>), which some local models put first."""
    text = re.sub(r"(?is)<think>.*?</think>", "", str(text or ""))
    return re.sub(r"(?is)^.*</think>", "", text).strip()


def _anthropic(model, prompt, schema, timeout=None, temperature=0.4, images=None):
    content = [{"type": "image", "source": {"type": "base64", "media_type": typ, "data": base64.b64encode(raw).decode()}}
               for raw, typ in (images or [])] + [{"type": "text", "text": _wrapped(prompt, schema)}]
    body = {"model": model, "max_tokens": 8192, "messages": [{"role": "user", "content": content}]}
    # Some models refuse temperature ("deprecated for this model"), so it is dropped on a refusal and asked again,
    # exactly as _openai does.
    r = None
    for extra in ({"temperature": temperature}, {}):
        r = httpx.post(f"{base_url()}/messages", json={**body, **extra}, timeout=timeout or 180,
                       headers={"x-api-key": key(), "anthropic-version": "2023-06-01"})
        if r.status_code not in (400, 422):
            break
    if r.status_code != 200:
        _fail(r, model)
    data = r.json()
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    u = data.get("usage") or {}
    return _parse(text), int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
