"""AI settings are saved per provider: switching services keeps each saved key, a blank key never replaces it, and
only explicit removal clears the selected provider's key. Synthetic keys only; no provider is contacted."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

DATA = tempfile.mkdtemp(prefix="pc-aikeys-")
os.environ["PEAKCUT_DATA"] = DATA
os.environ["DATABASE_URL"] = ""
os.environ.update(PEAKCUT_AI_PROVIDER="", PEAKCUT_AI_MODELS="", PEAKCUT_AI_KEY="", PEAKCUT_AI_KEY_FILE="",
                  PEAKCUT_AI_BASE_URL="")
sys.path.insert(0, ".")
from studio import ai, config  # noqa: E402

fails = []
GEM = "AIza-FAKE-gemini-key-1111222233334444"
DS = "sk-FAKE-deepseek-key-5555666677778888"
GEM2 = "AIza-FAKE-gemini-new-key-9999000011112222"
ENVKEY = "AIza-FAKE-env-only-key-3333444455556666"


_MISSING = object()


def check(name, ok, expected=_MISSING):
    if expected is not _MISSING:
        ok = ok == expected
    print(("PASS " if ok else "FAIL ") + name)
    ok or fails.append(name)


def fresh():
    ai._saved.update(at=None, data={})
    ai._checked.clear()
    config._kept.clear()


def ai_file():
    return Path(DATA) / "ai.json"


def wipe():
    ai_file().unlink(missing_ok=True)
    fresh()


def set_env(provider="", base="", key=""):
    config.AI_PROVIDER = provider
    config.AI_BASE_URL = base
    config.AI_MODELS = []
    os.environ["PEAKCUT_AI_PROVIDER"] = provider
    os.environ["PEAKCUT_AI_BASE_URL"] = base
    os.environ["PEAKCUT_AI_KEY"] = key
    config._kept.clear()


class Reply:
    def __init__(self, status, data):
        self.status_code, self._data, self.text = status, data, json.dumps(data)

    def json(self):
        return self._data


seen = []


def fake_get(url, params=None, headers=None, timeout=None):
    seen.append((url, dict(headers or {})))
    if "generativelanguage" in url:
        return Reply(200, {"models": [{"name": "models/gemini-fake", "supportedGenerationMethods": ["generateContent"]}]})
    return Reply(200, {"data": [{"id": "model-fake"}]})


ai.httpx.get = fake_get


def fake_post(url, json=None, headers=None, timeout=None):
    return Reply(200, {"candidates": [{"content": {"parts": [{"text": "ok"}]}}],
                       "usageMetadata": {"promptTokenCount": 2, "totalTokenCount": 3}})


ai.httpx.post = fake_post

# ---------------------------------------------------------------- legacy file becomes the active provider's record
wipe()
set_env()
ai_file().write_text(json.dumps({"provider": "openai", "models": ["gpt-legacy"], "base_url": "", "key": "sk-FAKE-legacy-key-1234567890"}), encoding="utf-8")
fresh()
c = ai.current()
check("a legacy single-record ai.json still selects its provider, model and key",
      (c["provider"], c["models"], c["key"]), ("openai", ["gpt-legacy"], "sk-FAKE-legacy-key-1234567890"))
pub = ai.public()
check("...and is exposed as that provider's saved record", (pub["provider"], pub["has_key"], pub["saved_here"]), ("openai", True, True))
openai_row = next(x for x in pub["providers"] if x["id"] == "openai")
check("...with its own hint and model, and no full key in public output",
      (openai_row["saved"], openai_row["has_key"], openai_row["key_hint"], openai_row["models"], "sk-FAKE-legacy-key-1234567890" in json.dumps(pub)),
      (True, True, "7890", ["gpt-legacy"], False))

# ---------------------------------------------------------------- Gemini -> DeepSeek -> Gemini, and back
wipe()
set_env()
ai.save("gemini", "gemini-fake-a", "", GEM)
ai.save("deepseek", "deepseek-fake-a", "", DS)
check("saving DeepSeek makes only DeepSeek active", (ai.current()["provider"], ai.current()["key"]), ("deepseek", DS))
pub = ai.public()
rows = {x["id"]: x for x in pub["providers"]}
check("Gemini's key is still saved beside the active DeepSeek record",
      (rows["gemini"]["saved"], rows["gemini"]["has_key"], rows["gemini"]["key_hint"], rows["gemini"]["models"]),
      (True, True, "4444", ["gemini-fake-a"]))
check("DeepSeek has its own hint/model, not Gemini's",
      (rows["deepseek"]["key_hint"], rows["deepseek"]["models"], rows["deepseek"]["has_key"]), ("8888", ["deepseek-fake-a"], True))
check("public output never contains either full key", not (GEM in json.dumps(pub) or DS in json.dumps(pub)), True)

r = ai.save("gemini", "gemini-fake-b", "", None)       # switching back with a blank key keeps Gemini's saved secret
check("switching back to Gemini with a blank key restores its key and model",
      (r["provider"], r["models"], ai.current()["key"]), ("gemini", ["gemini-fake-b"], GEM))
check("DeepSeek's saved record stayed intact",
      {x["id"]: x for x in r["providers"]}["deepseek"]["models"], ["deepseek-fake-a"])
r = ai.save("deepseek", "deepseek-fake-b", "", None)   # reverse direction too
check("switching back to DeepSeek with a blank key restores DeepSeek's key",
      (ai.current()["provider"], r["models"], ai.current()["key"]), ("deepseek", ["deepseek-fake-b"], DS))
r = ai.save("deepseek", "deepseek-fake-c", "", "")     # blank key from the page never replaces a saved secret
check("blank key replaces nothing, even on the active provider",
      (r["models"], ai.current()["key"]), (["deepseek-fake-c"], DS))

# file shape + permissions + fresh process reload
raw = json.loads(ai_file().read_text(encoding="utf-8"))
check("ai.json stores per-provider records and mirrors the active fields at the top level",
      (raw["provider"], raw["models"], raw["key"], raw["providers"]["gemini"]["key"], raw["providers"]["deepseek"]["key"]),
      ("deepseek", ["deepseek-fake-c"], DS, GEM, DS))
check("ai.json is mode 0600 and no temp file is left", (stat.S_IMODE(ai_file().stat().st_mode), bool(list(Path(DATA).glob(".ai-*")))), (0o600, False))

code = ("import json; from studio import ai; p=ai.public(); c=ai.current(); "
        "print(json.dumps({'provider':c['provider'],'models':c['models'],'has_key':bool(c['key']),'hint':p['key_hint'],"
        "'rows':{x['id']:[x['saved'],x['has_key'],x['key_hint'],x['models']] for x in p['providers']}}))")
env = {**os.environ, "PEAKCUT_DATA": DATA, "PEAKCUT_AI_PROVIDER": "", "PEAKCUT_AI_MODELS": "", "PEAKCUT_AI_KEY": "",
       "PEAKCUT_AI_KEY_FILE": "", "PEAKCUT_AI_BASE_URL": "", "PYTHONPATH": os.getcwd()}
fresh_out = json.loads(subprocess.run([sys.executable, "-c", code], cwd=os.getcwd(), env=env, capture_output=True, text=True, check=True).stdout)
check("a fresh process reads both saved providers and the active one from disk",
      (fresh_out["provider"], fresh_out["models"], fresh_out["hint"], fresh_out["rows"]["gemini"][0:3], fresh_out["rows"]["deepseek"][0:3]),
      ("deepseek", ["deepseek-fake-c"], "8888", [True, True, "4444"], [True, True, "8888"]))

# replacement only changes that provider
ai.save("gemini", "gemini-fake-c", "", GEM2)
pub = ai.public(); rows = {x["id"]: x for x in pub["providers"]}
check("replacing Gemini's key changes only Gemini",
      (ai.current()["key"], rows["gemini"]["key_hint"], rows["deepseek"]["key_hint"], ai.current()["provider"]),
      (GEM2, "2222", "8888", "gemini"))

# switching to a never-saved provider without a key is refused, and changes nothing
try:
    ai.save("groq", "llama-fake", "", None)
    refused = False
except ValueError:
    refused = True
check("switching to a provider with no saved key demands an explicit key", (refused, ai.current()["provider"], ai.current()["key"]), (True, "gemini", GEM2))

# ---------------------------------------------------------------- explicit removal only for the selected/current provider
ai.remove_key("deepseek")
pub = ai.public(); rows = {x["id"]: x for x in pub["providers"]}
check("removing DeepSeek's key leaves the active Gemini key untouched",
      (ai.current()["provider"], ai.current()["key"], rows["deepseek"]["has_key"], rows["gemini"]["has_key"]),
      ("gemini", GEM2, False, True))
try:
    ai.save("deepseek", "deepseek-fake-d", "", None)
    refused = False
except ValueError:
    refused = True
check("a removed provider cannot be re-enabled with a blank key", refused, True)

# removing the current provider's key cannot be resurrected by a matching .env key
set_env("gemini", "", ENVKEY)
ai.remove_key("gemini")
pub = ai.public()
check("removing the active key clears it even when .env has a matching provider and endpoint",
      (ai.current()["key"], ai.ready(), pub["has_key"], pub["key_hint"]), ("", False, False, ""))
raw = json.loads(ai_file().read_text(encoding="utf-8"))
check("...and the stored record/top-level key are empty, not the .env secret",
      (raw["key"], raw["providers"]["gemini"]["key"], ENVKEY in ai_file().read_text(encoding="utf-8")), ("", "", False))
try:
    ai.save("gemini", "gemini-fake-d", "", None)
    refused = False
except ValueError:
    refused = True
check("...and saving it again with a blank key is refused", refused, True)

# removing an env-only key also persists the removal so .env cannot bring it back
wipe()
set_env("gemini", "", ENVKEY)
check("before removal the .env key serves the matching provider", (ai.current()["provider"], ai.current()["key"]), ("gemini", ENVKEY))
ai.remove_key()
check("removing an env-only key writes an explicit empty key", (ai.current()["key"], ai.ready(), ENVKEY in ai_file().read_text(encoding="utf-8")), ("", False, False))

# ---------------------------------------------------------------- legacy .env key only for matching provider and endpoint
wipe()
set_env("gemini", "", ENVKEY)
ai.save("gemini", "gemini-env-model", "", None)       # allowed: same provider and endpoint as .env
raw = json.loads(ai_file().read_text(encoding="utf-8"))
check("saving with blank key can use a matching .env key without copying the secret to disk",
      (ai.current()["provider"], ai.current()["key"], raw["providers"]["gemini"]["key"], ENVKEY in ai_file().read_text(encoding="utf-8")),
      ("gemini", ENVKEY, None, False))
set_env("deepseek", "", "sk-FAKE-env-deepseek-1234567890")
check("changing the .env provider does not lend that key to the saved Gemini provider", ai.current()["key"], "")
set_env("gemini", "", ENVKEY)

# different endpoint safety: saved keys never travel to another host
wipe()
set_env()
ai.save("gemini", "gemini-fake-e", "", GEM)
seen.clear()
found = ai.list_models("gemini")
check("the saved Gemini key is sent only to Gemini's own endpoint",
      (found, seen and seen[0][0].startswith("https://generativelanguage.googleapis.com/"), seen and seen[0][1].get("x-goog-api-key")),
      (["gemini-fake"], True, GEM))
seen.clear()
try:
    ai.list_models("gemini", address="https://evil.example/v1")
    blocked = False
except ValueError as e:
    blocked = "Paste the key" in str(e)
check("asking for models at a different host with a blank key is refused, with no request and no key sent",
      (blocked, seen), (True, []))
seen.clear()
out = ai.list_models("gemini", address="https://evil.example/v1", with_key="AIza-FAKE-explicit-new-key-0000")
check("an explicitly typed key may be used for a new address",
      (seen and seen[0][0] == "https://evil.example/v1", seen and seen[0][1].get("x-goog-api-key") == "AIza-FAKE-explicit-new-key-0000"),
      (True, True))

ai.save("custom", "custom-fake", "https://old.example/v1", "sk-FAKE-custom-old-key-123456")
seen.clear()
ai.list_models("custom", address="https://new.example/v1")
check("a custom endpoint change never receives the old custom key",
      (seen and seen[0][0] == "https://new.example/v1/models", seen and "Authorization" not in seen[0][1]), (True, True))
ai.save("custom", "custom-fake", "https://new.example/v1", None)
check("saving a changed custom address with a blank key drops the old key", ai.current()["key"], "")
seen.clear()
ai.list_models("custom", address="https://new.example/v1")
check("...and the new endpoint gets no Authorization header", seen and "Authorization" not in seen[0][1], True)
ai.save("custom", "custom-fake", "https://new.example/v1", "sk-FAKE-custom-new-key-654321")
seen.clear()
ai.list_models("custom", address="https://new.example/v1")
check("...until a new key is explicitly saved for it",
      seen and seen[0][1].get("Authorization") == "Bearer sk-FAKE-custom-new-key-654321", True)

# a different saved provider's key is never used
wipe(); set_env()
ai.save("gemini", "gemini-fake-f", "", GEM)
ai.save("deepseek", "deepseek-fake-f", "", DS)
seen.clear()
ai.list_models("gemini")
check("Gemini model listing uses Gemini's key, never the active DeepSeek key",
      (seen[-1][1].get("x-goog-api-key") == GEM, "Authorization" not in seen[-1][1]), (True, True))

# .env key endpoint safety
wipe()
set_env("custom", "https://env.example/v1", ENVKEY)
ai.list_models("custom", address="https://other.example/v1")
check("the .env key is not sent to a different custom address", "Authorization" not in seen[-1][1], True)
ai.list_models("custom", address="https://env.example/v1")
check("...but is used for the matching .env address", seen[-1][1].get("Authorization") == "Bearer " + ENVKEY, True)

# ---------------------------------------------------------------- one request keeps one snapshot while the dashboard changes
def race_request(fn, failure=False):
    ai.save("gemini", "race-model", "", GEM)       # active Gemini, its own key
    started, release = threading.Event(), threading.Event()
    seen = []

    def post(url, json=None, headers=None, timeout=None):
        seen.append((url, dict(headers or {})))
        started.set()
        if not release.wait(8):
            raise RuntimeError("test post was never released")
        if failure:
            return Reply(401, {"error": {"message": "refused " + GEM}})
        return Reply(200, {"candidates": [{"content": {"parts": [{"text": '{"items": []}'}]}}],
                           "usageMetadata": {"promptTokenCount": 1, "totalTokenCount": 2}})

    ai.httpx.post = post
    result = {}

    def run():
        try:
            result["out"] = fn()
        except Exception as e:  # noqa: BLE001
            result["err"] = e

    t = threading.Thread(target=run)
    t.start()
    if not started.wait(8):
        raise RuntimeError("test request never started")
    # While the request is in flight, change the active provider and key. The in-flight request must not change.
    ai.save("deepseek", "race-deepseek", "", DS)
    release.set()
    t.join(8)
    return seen, result


for name, fn in (("call", lambda: ai.call("race-model", "hello", {"type": "ARRAY", "items": {"type": "STRING"}})),
                 ("hear", lambda: ai.hear("race-model", "hello", (b"x", "audio/ogg"), {"type": "ARRAY", "items": {"type": "STRING"}})),
                 ("see", lambda: ai.see("look", b"jpeg"))):
    seen, result = race_request(fn)
    check(f"{name}: the in-flight request keeps the Gemini address after a dashboard switch",
          (bool(seen) and "generativelanguage.googleapis.com" in seen[0][0], "deepseek" not in seen[0][0].lower()), (True, True))
    check(f"{name}: the in-flight request keeps the Gemini key, never DeepSeek's",
          (seen and seen[0][1].get("x-goog-api-key") == GEM, DS not in json.dumps(seen[0][1])), (True, True))
    check(f"{name}: the request still completed and DeepSeek is now active", ("out" in result, ai.current()["provider"]), (True, "deepseek"))

seen, result = race_request(lambda: ai.call("race-model", "hello", {"type": "ARRAY", "items": {"type": "STRING"}}), failure=True)
err = result.get("err")
check("an error from the old request is redacted with the old key, not the newly active one",
      (err is not None, GEM not in str(err) and "<key>" in str(err)), (True, True))
why = ai.explain(err)
check("...and it explains the provider that actually failed",
      ("Gemini" in why and "DeepSeek" not in why), True)
ai.httpx.post = fake_post

# ---------------------------------------------------------------- admin only, and public never returns a full key
from fastapi import HTTPException  # noqa: E402
from studio import server  # noqa: E402

def req(admin):
    return SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(is_admin=admin, disabled=False), agent_token=None))

for name, fn in (("GET /api/ai", server.ai_get), ("PUT /api/ai", lambda r: server.ai_put(r, {"provider": "gemini", "models": "m", "key": GEM})),
                 ("DELETE /api/ai/key", lambda r: server.ai_remove_key(r))):
    try:
        fn(req(False))
        denied = False
    except HTTPException as e:
        denied = e.status_code == 404
    check(f"{name} is admin-only", denied, True)
pub_admin = server.ai_get(req(True))
check("admin GET /api/ai returns metadata without any full key",
      (isinstance(pub_admin, dict), any(k in json.dumps(pub_admin) for k in (GEM, DS, GEM2, ENVKEY))), (True, False))

print("\nALL PASS" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
