"""Output language settings: captions, heading and post text, each picked per video, per streamer or for the whole
account, with "inherit" kept apart from "auto (as spoken)". No AI key and no API credits are used: the AI is stood in
for, and every text is checked without ffmpeg."""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-outlang-")
os.environ.update(DATABASE_URL="", PEAKCUT_VERIFY_EMAIL="0", PEAKCUT_ACCOUNTS="0")
sys.path.insert(0, ".")
from studio import accounts, auth, brain, config, creators, ctx, db, hashtags, jobs, outlang, posting, transcribe  # noqa: E402

db.init()
fails = []


def check(name, ok, got=None):
    if got is not None:
        ok = ok == got
    print(("PASS " if ok else "FAIL ") + name + (f"   got {ok!r}" if got is not None and not ok else ""))
    ok or fails.append(name)


EN_CLIP = {"start": 0, "end": 20, "score": 80, "category": "clutch", "hook": "He hit that shot",
           "title": "The shot nobody expected", "description": "He hits it from across the map.",
           "hashtags": ["gaming", "clutch"], "highlight_words": ["shot"], "reason": "A clutch play."}
WORDS = [{"w": (w + "." if i and i % 5 == 0 else w), "s": i * 1.2, "e": i * 1.2 + 0.9} for i, w in enumerate(
    "no way he just hit that shot from across the whole map are you kidding me right now and nobody can believe it".split())]

u, _ = auth._create("lang@example.com", "Lang", password_hash="x")


def make_job(options=None, creator=None):
    with ctx.as_user(u.id):
        return jobs.create({"type": "file", "path": "", "name": "v.mp4"}, options or {}, enqueue=False, creator=creator)


# ---------------------------------------------------------------- the three levels, and inherit vs auto
with ctx.as_user(u.id):
    g = {"cap_lang": "en", "hook_lang": "en", "metadata_lang": "en"}
    check("per video wins over the streamer and the account",
          outlang.resolve(g, {"cap_lang": "es"}, {"cap_lang": "de"})["cap_lang"], "de")
    check("an empty (inherit) video pick falls through to the streamer",
          outlang.resolve(g, {"cap_lang": "es"}, {"cap_lang": ""})["cap_lang"], "es")
    check("an inherit streamer falls through to the account",
          outlang.resolve(g, {"cap_lang": ""}, {})["cap_lang"], "en")
    check("with nothing picked anywhere, the old behaviour (as spoken) is kept",
          outlang.resolve({}, {}, {})["cap_lang"], "auto")
    check("inherit and auto are different values", (outlang.normalize(""), outlang.normalize("auto")), ("", "auto"))

    # the account default, saved and read back (what a restart sees)
    accounts.save_settings({"cap_lang": "en", "hook_lang": "en", "metadata_lang": "en"})
    saved = json.loads((config.user_dir(u.id) / "accounts" / "settings.json").read_text(encoding="utf-8"))
    check("the account's output languages are saved on disk", (saved["cap_lang"], saved["hook_lang"], saved["metadata_lang"]) == ("en", "en", "en"))
    check("...and read back after the in-memory copy is dropped",
          (accounts._settings_mem.pop(u.id, None) or accounts.settings())["cap_lang"], "en")

    c = creators.create({"name": "Se7en", "channel": "https://www.twitch.tv/se7en"})
    check("a new streamer inherits the account's setting", c["cap_lang"], "")
    j = make_job(creator=c["id"])
    check("a video of that streamer gets the account's English", j["out_lang"]["cap_lang"], "en")
    check("...and writes it down on the job, not only in memory", j["options"]["out_lang"]["cap_lang"], "en")

    creators.update(c["id"], {"cap_lang": "es", "hook_lang": "en", "metadata_lang": "en"})
    j = make_job(creator=c["id"])
    check("a streamer's own pick wins over the account", (j["out_lang"]["cap_lang"], j["out_lang"]["hook_lang"]), ("es", "en"))
    j = make_job({"cap_lang": "fr"}, creator=c["id"])
    check("a video's own pick wins over the streamer", j["out_lang"]["cap_lang"], "fr")

    # a job saved before this feature: empty cap_lang meant as-spoken
    old = {"id": "old", "options": {"cap_lang": ""}, "creator": None, "lang": "id"}
    check("an old job keeps the old as-spoken behaviour", outlang.for_job(old)["cap_lang"], "auto")
    old["options"]["cap_lang"] = "de"
    check("an old job with a caption language keeps it", outlang.for_job(old)["cap_lang"], "de")
    old_creator = creators._fix({**creators.DEFAULTS, "id": "old-one", "name": "Old"})
    check("an old streamer keeps as-spoken captions", (old_creator["cap_lang"], old_creator["hook_lang"]), ("auto", "auto"))

    # invalid input never becomes a language nobody picked
    check("an unknown language on a video inherits safely", jobs.clean_options({"cap_lang": "klingon"})["cap_lang"], "")
    try:
        accounts.save_settings({"cap_lang": "klingon"})
        bad = False
    except ValueError:
        bad = True
    check("an unknown language in Settings is refused with a clear error", bad)

# ---------------------------------------------------------------- the AI is asked for the right language
with ctx.as_user(u.id):
    english = {"cap_lang": "en", "hook_lang": "en", "metadata_lang": "en"}
    mixed = {"cap_lang": "id", "hook_lang": "en", "metadata_lang": "en"}
    auto = {"cap_lang": "auto", "hook_lang": "auto", "metadata_lang": "auto"}
    check("with auto everywhere, the old rules are used word for word",
          brain.output_rules(auto) == brain.LEGACY_OUTPUT)
    note = brain.output_rules(english)
    check("with English picked, the hook and the post text are asked for in English",
          "hook: in English." in note and "title, description and hashtags: in English." in note)
    check("...names are told to stay as they are", "never translated" in note)
    check("...and highlight words follow the captions", "highlight_words: words actually said" in note and "English" in note)
    check("captions in Indonesian with English post text: each is asked for its own way",
          "in Indonesian" in brain.output_rules(mixed) and "title, description and hashtags: in English." in brain.output_rules(mixed))

    with patch.object(brain, "ask_ai", return_value=([EN_CLIP], "m", 10)) as ai:
        got, _ = brain.find_clips(WORDS, np.zeros(80, dtype=np.float32), 30, "Stream", "Se7en", 3, 15, 60,
                                  lambda m: None, out_lang=english)
        prompt = ai.call_args.args[0]
    check("the clip finder writes the heading and post text in English in its first call",
          "hook: in English." in prompt and "hashtags: in English." in prompt and got[0]["hook"] == EN_CLIP["hook"])
    check("...without a second AI call to translate metadata", ai.call_count, 1)

    with patch.object(brain, "ask_ai", return_value=([EN_CLIP], "m", 10)) as ai:
        brain.find_clips(WORDS, np.zeros(80, dtype=np.float32), 30, "Stream", "Se7en", 3, 15, 60,
                         lambda m: None, out_lang=auto)
        check("with auto, the finder prompt is the old one (no new instruction)", "The person posting picked" not in ai.call_args.args[0])

    # a streamer's live check and a buffered review ask the same way
    with patch.object(brain, "ask_ai", return_value=([EN_CLIP], "m", 10)) as ai:
        brain.judge_transcript(WORDS, 0, 30, "Stream", "Se7en", 15, 60, (), 1, False, out_lang=english)
        check("the live words judge asks for English too", "hook: in English." in ai.call_args.args[0])
    with patch.object(brain, "ask_ai", return_value=([EN_CLIP], "m", 10)) as ai:
        brain.review_buffer(WORDS, 0, 30, [], "Stream", "Se7en", 15, 60, 70, out_lang=english)
        check("the buffered quality review asks for English too", "hook: in English." in ai.call_args.args[0])

    # metadata written again later, from the same job
    job = make_job({"cap_lang": "en", "hook_lang": "en", "metadata_lang": "en"})
    job.update(title="Stream", uploader="Se7en", duration=60.0, width=1920, height=1080,
               clips=[{"id": "clip01", "start": 0.0, "end": 20.0, "status": "done", "title": "Old", "description": "",
                       "hashtags": [], "hook": "Old", "score": 80, "version": 1}])
    d = Path(job["dir"])
    (d / "words.json").write_text(json.dumps(WORDS), encoding="utf-8")
    (d / "clips").mkdir(exist_ok=True)
    jobs.save(job)
    with patch.object(brain, "ask_ai", return_value=([EN_CLIP], "m", 10)) as ai:
        from studio import server
        out = server.clip_write(job["id"], "clip01")
    check("Write again with AI writes in the job's English", "hook: in English." in ai.call_args.args[0] and out["title"] == EN_CLIP["title"])
    check("...and still does not save it until the person does", job["clips"][0]["title"] == "Old")

# ---------------------------------------------------------------- what comes back is checked
with ctx.as_user(u.id):
    en = {"cap_lang": "en", "hook_lang": "en", "metadata_lang": "en"}
    clip = {"hook": "He hit that shot", "title": "The shot nobody expected",
            "description": "He hits it from across the map."}
    check("English text passes an English check", outlang.verify_clip(clip, en)["ok"], True)
    clip.update(hook="Dia tidak percaya apa yang dia lakukan di sana", title="Tembakan yang tidak diduga",
                description="Dia benar benar tidak percaya bahwa dia bisa melakukan itu dan semua orang di sana juga tidak percaya apa yang mereka lihat.")
    r = outlang.verify_clip(clip, en, [{"w": w} for w in "dia benar benar tidak percaya bahwa dia bisa melakukan itu dan semua orang di sana juga tidak percaya".split()])
    check("Indonesian text under an English pick is caught before it is posted", r["ok"], False)
    check("...and says which parts are wrong", "heading" in r["why"] and "captions" in r["why"])
    check("...and is kept on the clip for the page and the post queue", clip["lang_check"]["ok"], False)

    clip.update(text_edited=True, hook_edited=True)
    check("ownership does not bypass the language check", outlang.verify_clip(clip, en)["ok"], False)
    check("...and the text is left exactly as the person left it",
          (clip["hook"], clip["title"]), ("Dia tidak percaya apa yang dia lakukan di sana", "Tembakan yang tidak diduga"))
    clip.update(text_edited=False, hook_edited=False)
    clip.update(title="The shot nobody expected", description="He hits it from across the map.",
                hook="He hit that shot")
    outlang.verify_clip(clip, en)
    check("corrected text clears the hold", (clip["lang_check"]["ok"], clip.get("post_held")), (True, None))
    # a field known wrong stays wrong while the later check cannot tell (short / unknown), and clears only on positive evidence
    clip = {"title": "Tembakan yang tidak diduga itu benar benar tidak terjadi di sana dan semua orang juga tidak percaya",
            "description": "He hits it from across the map."}
    check("a known-wrong title is held first", outlang.verify_clip(clip, en)["ok"], False)
    clip["title"] = "Ujian singkat"                  # too short to judge: unknown, not proven English
    check("an inconclusive edited title does not clear a known hold", outlang.verify_metadata(clip, en)["ok"], False)
    clip["title"] = "The shot nobody expected"      # positive English evidence
    check("a clearly English title clears it", outlang.verify_metadata(clip, en)["ok"], True)
    dev = {"cap_lang": "hi", "hook_lang": "hi", "metadata_lang": "hi"}
    hi = {"hook": "उसने वह शॉट मारा", "title": "वह शॉट जिसकी किसी ने उम्मीद नहीं की", "description": "उसने पूरे नक्शे से मारा।"}
    check("Hindi in Devanagari passes a Hindi check", outlang.verify_clip(hi, dev)["ok"], True)
    check("Hindi written in Roman letters is caught", outlang.text_ok("usne woh shot maar diya yaar kya baat hai", "hi"), False)

    # highlight words follow the captions that are really drawn
    drawn = [{"w": w, "s": i, "e": i + 0.5} for i, w in enumerate("He hit that insane shot".split())]
    got = outlang.align_highlights(drawn, ["Dia", "tembakan"])
    check("after a translation, old highlight words are replaced by words on screen", " ".join(got), "insane shot")
    got = outlang.align_highlights(drawn, ["shot", "hit"])
    check("highlight words that are still on screen are kept in order", " ".join(got), "hit shot")

# ---------------------------------------------------------------- automatic publishing waits, a person decides
with ctx.as_user(u.id):
    creator = creators.create({"name": "Auto", "channel": "https://www.twitch.tv/auto", "autopost": True,
                               "accounts": ["acc_yt"], "post_min_score": 0})
    accounts._put({"id": "acc_yt", "platform": "youtube", "name": "Channel", "added": 1.0})
    creators.update(creator["id"], {"autopost": True, "accounts": ["acc_yt"], "post_min_score": 0})
    job = make_job(creator=creator["id"])
    job.update(status="done", title="Stream", clips=[{"id": "clip01", "status": "done", "score": 90, "file": "clip01.mp4",
                                                       "title": "Tembakan itu", "description": "Dia melakukannya.",
                                                       "hook": "Dia melakukannya", "start": 0, "end": 10,
                                                       "lang_check": {"ok": False, "why": "the heading", "issues": ["the heading"]}}])
    posting.on_clip_ready(job, job["clips"][0])
    queued = [p for p in posting._mine() if p["job"] == job["id"]]
    check("a clip whose text is in the wrong language is not posted by itself", queued, [])
    check("...it is marked as held, with the reason", (job["clips"][0].get("post_held"), "heading" in job["clips"][0].get("post_held_why", "")), (True, True))
    check("...and its clip and source are left alone", (job["clips"][0]["status"], Path(job["dir"]).exists()), ("done", True))

    job["clips"][0]["lang_check"] = {"ok": True, "why": "", "issues": []}
    posting.on_clip_ready(job, job["clips"][0])
    check("the same clip passes once corrected, and is queued", len([p for p in posting._mine() if p["job"] == job["id"]]), 1)

# ---------------------------------------------------------------- hashtags and a person's own text
with ctx.as_user(u.id):
    camp = creators.lib_add({"name": "Brand deal"})[0]
    creators.lib_edit(camp["key"], {"hashtags": ["Brand", "ad"]})
    camp = creators.campaign(None, camp["key"])
    got = creators.with_tags({"campaigns": []}, ["brand", "gaming", "AD", "Brand"], camp["key"])
    check("a campaign's required hashtags stay first, exactly, and never twice",
          got, ["Brand", "ad", "gaming"])
    check("the campaign hashtag helper keeps case-insensitive duplicates out", hashtags.merge(["Brand", "ad"], ["brand", "AD", "funny"]),
          ["Brand", "ad", "funny"])

    job = make_job({"metadata_lang": "en"})
    job.update(status="done", clips=[{"id": "clip01", "status": "done", "start": 0, "end": 10,
                                      "title": "My own title", "description": "Kata-kata saya sendiri",
                                      "hashtags": ["mine"], "score": 80}])
    (Path(job["dir"]) / "clips").mkdir(exist_ok=True)
    (Path(job["dir"]) / "words.json").write_text(json.dumps(WORDS), encoding="utf-8")
    jobs.save(job)
    clip = job["clips"][0]
    jobs.save_post_text(job, clip, {"title": "My own English title", "description": "These are my own words", "hashtags": "mine"})
    check("saving a person's own text marks title and description as theirs",
          (clip.get("title_edited"), clip.get("description_edited"), clip.get("text_edited")), (True, True, True))
    check("...and the language check accepts the English text", outlang.verify_metadata(clip, {"metadata_lang": "en"})["ok"], True)
    with patch.object(brain, "ask_ai", return_value=([EN_CLIP], "m", 10)):
        from studio import server
        server.clip_write(job["id"], "clip01")
    check("Write again with AI never overwrites saved text by itself", clip["title"], "My own English title")

# ---------------------------------------------------------------- a hashtag-only edit must not release the hold
with ctx.as_user(u.id):
    job = make_job({"metadata_lang": "en"})
    job.update(status="done", clips=[{"id": "clip01", "status": "done", "start": 0, "end": 10,
                                      "title": "Tembakan yang tidak diduga itu benar benar tidak terjadi di sana dan semua orang juga tidak percaya",
                                      "description": "Dia benar benar tidak percaya bahwa dia bisa melakukan itu dan semua orang di sana juga tidak percaya.",
                                      "hashtags": ["lama"], "score": 80}])
    (Path(job["dir"]) / "clips").mkdir(exist_ok=True)
    jobs.save(job)
    clip = job["clips"][0]
    outlang.verify_clip(clip, {"cap_lang": "en", "hook_lang": "en", "metadata_lang": "en"})
    clip["post_held"] = True
    check("the wrong-language post text starts held", (clip["lang_check"]["ok"], clip["post_held"]), (False, True))
    clip["hashtags_in_description"] = True      # the description ends with its tags: changing tags rebuilds that line
    jobs.save_post_text(job, clip, {"hashtags": "baru"})
    check("editing only hashtags does not release the hold, even when they live in the description",
          (clip["lang_check"]["ok"], clip.get("post_held")), (False, True))
    check("...both title and description are still named", clip["lang_check"]["issues"], ["the title", "the description"])
    check("...and neither is marked as written by a person",
          (clip.get("title_edited"), clip.get("description_edited")), (False, False))
    jobs.update_text(job["id"], clip["id"], {"title": clip["title"], "description": clip["description"], "hashtags": "lagi"})
    check("the exact all-fields UI PATCH on a hashtag edit still holds",
          (clip["lang_check"]["ok"], clip.get("post_held")), (False, True))
    check("...without marking unchanged title or description as human",
          (clip.get("title_edited"), clip.get("description_edited")), (False, False))
    check("...and the API path names both wrong fields", clip["lang_check"]["issues"], ["the title", "the description"])
    jobs.save_post_text(job, clip, {"title": "The shot nobody expected"})
    check("fixing only the title leaves the description held", (clip["lang_check"]["ok"], clip["lang_check"]["issues"]), (False, ["the description"]))
    jobs.save_post_text(job, clip, {"description": "He hits it from across the map."})
    check("fixing both fields releases the hold", (clip["lang_check"]["ok"], clip.get("post_held")), (True, None))

# ---------------------------------------------------------------- caption translation status is honest
ar_words = [{"w": w, "s": i * 0.5, "e": i * 0.5 + 0.4} for i, w in enumerate("مرحبا يا صديقي كيف حالك اليوم".split())]
orig_translate = brain.translate_caption_words
try:
    brain.translate_caption_words = lambda w, l, t="": [dict(x, w="hello") for x in w]
    st = {}
    out = brain.english_captions(ar_words, "ar", status=st)
    check("a successful translation is reported as English", (st.get("ok"), st.get("english"), st.get("fallback")), (True, True, False))
    check("...and the words really are the translated ones", all(w["w"] == "hello" for w in out), True)
    def no_translate(*a, **k):
        raise RuntimeError("the AI did not answer")
    brain.translate_caption_words = no_translate
    st = {}
    out = brain.english_captions(ar_words, "ar", status=st)
    check("a failed translation is not reported as English", (st.get("ok"), st.get("english"), st.get("fallback")), (False, False, True))
    check("...the fallback is marked honestly and stays in Roman letters", bool(st.get("why")) and all(not brain.roman.needs_roman(w["w"]) for w in out), True)
    brain.translate_caption_words = lambda w, l, t="": [dict(x) for x in w]      # an AI that echoes the source
    st = {}
    brain.english_captions(ar_words, "ar", status=st)
    check("a translation that comes back unchanged is a failure, not English",
          (st.get("ok"), st.get("english"), st.get("fallback"), st.get("why")),
          (False, False, True, "the translation came back unchanged"))
finally:
    brain.translate_caption_words = orig_translate

# ---------------------------------------------------------------- caption timing, and no needless AI calls
said = [{"w": w, "s": s, "e": s + 0.3} for w, s in [("Hola", 0.0), ("amigo", 0.4), ("qué", 0.8), ("pasó", 1.2)]]
reply = {"lines": ["Hey friend what happened"], "hook": ""}
with patch.object(brain, "ask_ai", return_value=(reply, "m", 10)):
    got, _ = brain.translate_captions(said, "en")
check("a translated caption stays inside the time its own line is said",
      min(w["s"] for w in got) >= 0 and max(w["e"] for w in got) <= 1.5)

# render_one, with ffmpeg and the AI stubbed out: which AI calls a caption language causes
d = Path(tempfile.mkdtemp())
(d / "clips").mkdir()
src = d / "v.mp4"
src.write_bytes(b"x")
calls = []
heard = [{"w": w, "s": 1.0 + i, "e": 1.5 + i} for i, w in enumerate("so what happened was crazy".split())]
brain.listen = lambda *a, **k: (calls.append("listen"), {"start": 0.5, "end": 20.0, "lang": k.get("spoken") or "en",
                                                          "words": list(heard), "hook": "A heading"})[1]
brain.fix_heard = lambda w, *a, **k: (calls.append("proofread"), [dict(x, w=x["w"].upper()) for x in w])[1]
brain.translate_captions = lambda w, *a, **k: (calls.append("translate"), (w, ""))[1]
brain.english_captions = lambda w, *a, **k: (calls.append("tidy"), w)[1]
transcribe.transcribe = lambda pcm, **k: []
jobs._clip_sound = lambda s, a, b: ((b"x", "audio/ogg"), np.zeros(16000, dtype=np.int16))
jobs.render.render_clip = lambda *a, **k: {"file": "c.mp4", "cover": "c.jpg"}
config.LISTEN, jobs.ai.ready, jobs.ai.provider = True, lambda: True, lambda: "gemini"
jobs.save = lambda j: None


def render(lang, out, spoken="en", heard_words=None, source_words=None, extra=None):
    calls.clear()
    clip = {"id": "c1", "start": 1.0, "end": 19.0, "score": 80, "hook": "A heading", "title": "t", "description": "",
            "hashtags": [], "look": {"cap": {"show": True}, "hook": {"show": True}}}
    clip.update(extra or {})
    job = {"id": "j", "dir": str(d), "source_path": str(src), "duration": 60, "clips": [clip], "creator": None,
           "options": {"out_lang": out}, "out_lang": out, "lang": lang, "title": "x", "width": 1920, "height": 1080}
    if heard_words is not None:
        clip["heard"] = {"a": 0.0, "b": 25.0, "lang": spoken, "words": heard_words}
    if source_words is not None:
        clip["version"] = 1          # already made once: skip the listening step, test the fallback path itself
    jobs.render_one(job, clip, list(source_words or []))
    return clip


en = {"cap_lang": "en", "hook_lang": "en", "metadata_lang": "en"}
auto = {"cap_lang": "auto", "hook_lang": "auto", "metadata_lang": "auto"}
c = render("en", auto)
check("English audio, auto: captions are not translated into English again", "translate" in calls, False)
c = render("id", en, spoken="id")
check("Indonesian audio with English captions: translated once", "translate" in calls, True)
c = render("es", en, spoken="es")
check("Spanish audio with English captions: translated once", "translate" in calls, True)
c = render("en", {"cap_lang": "id", "hook_lang": "en", "metadata_lang": "en"})
check("English audio, Indonesian captions: translated once", "translate" in calls, True)
c = render("en", auto, heard_words=list(heard))
check("a clip already heard by the AI is not translated when auto is English", "translate" in calls, False)

# an AI that heard another script is not assumed to have written English: it is translated once
c = render("ar", en, spoken="ar", heard_words=list(heard))
check("Arabic audio with English captions is still translated (no guessed English)", "translate" in calls, True)

# the render path keeps the honest status: success clears the hold, failure keeps it
def english_ok(w, *a, **k):
    calls.append("tidy")
    k["status"].update(ok=True, english=True, fallback=False, why="translated")
    return [dict(x, w="HELLO") for x in w]


def english_fail(w, *a, **k):
    calls.append("tidy")
    k["status"].update(ok=False, english=False, fallback=True, why="translation failed")
    return [dict(x, w="HALO") for x in w]


def no_translate(*a, **k):
    raise RuntimeError("the AI did not answer")


src_words = [{"w": w, "s": 1.0 + i, "e": 1.5 + i} for i, w in enumerate("halo apa kabar semua kawan di sini".split())]
brain.english_captions = english_ok
c = render("id", en, source_words=src_words)
check("a successful caption translation passes the check", (c["caption_status"]["ok"], c["caption_status"]["english"], c["lang_check"]["ok"]), (True, True, True))
check("...and is not translated a second time", "translate" in calls, False)

brain.english_captions = english_fail
brain.translate_captions = no_translate
c = render("id", en, source_words=src_words)
check("a caption fallback is recorded honestly", (c["caption_status"]["ok"], c["caption_status"]["fallback"], c["caption_status"]["why"]),
      (False, True, "the caption translation failed"))
check("...and holds the clip even though the fallback is in Roman letters", c["lang_check"]["ok"], False)
check("...naming the captions", "captions" in (c["lang_check"]["why"] or ""), True)

# a cached translation whose provenance points at another target is not trusted
es_words = [{"w": w, "s": 2.0 + i * 0.8, "e": 2.6 + i * 0.8} for i, w in enumerate("hola amigos esto es una prueba corta".split())]
brain.translate_captions = lambda w, *a, **k: (calls.append("translate"), (es_words, ""))[1]
c = render("es", {"cap_lang": "es", "hook_lang": "en", "metadata_lang": "en"}, heard_words=list(heard), extra={
    "trans_for": [1.0, 19.0, "en2", "es"], "trans_words": es_words,
    "trans_status": {"ok": False, "english": False, "fallback": True, "why": "the caption translation failed"},
    "trans_status_for": [1.0, 19.0, "en2", "fr"]})
check("a cache whose proof belongs to another language is translated again", "translate" in calls, True)
check("...and the fresh Spanish translation passes", (c["caption_status"]["ok"], c["caption_status"]["english"]), (True, False))

# short samples and transliteration cannot pass as English just because the call succeeded
short_ar = ar_words[:4]
brain.translate_caption_words = lambda w, l, t="": [dict(x) for x in w]
st = {}
brain.english_captions(short_ar, "ar", status=st)
check("a short echoed sample is not accepted as English", (st.get("ok"), st.get("english"), st.get("fallback")), (False, False, True))
brain.translate_caption_words = lambda w, l, t="": [dict(x, w=brain.roman.to_roman(x["w"])) for x in w]
st = {}
brain.english_captions(ar_words, "ar", status=st)
check("a Roman transliteration is not accepted as English", (st.get("ok"), st.get("english"), st.get("fallback")), (False, False, True))
brain.translate_caption_words = orig_translate

# caches carry their proof: a failed first render stays held, and a proven one is reused without new AI calls
def cache_clip():
    return {"id": f"c{len(calls)}", "start": 1.0, "end": 19.0, "score": 80, "hook": "A heading", "title": "t",
            "description": "", "hashtags": [], "captions": True, "version": 1, "listen_error": "test",
            "look": {"cap": {"show": True}, "hook": {"show": True}}}


def cache_job(clip, out):
    return {"id": "j", "dir": str(d), "source_path": str(src), "duration": 60, "clips": [clip], "creator": None,
            "options": {"out_lang": out}, "out_lang": out, "lang": "id", "title": "x", "width": 1920, "height": 1080}


tidy_calls = [0]


def english_ok_count(w, *a, **k):
    tidy_calls[0] += 1
    k["status"].update(ok=True, english=True, fallback=False, why="translated")
    return [dict(x, w="HELLO") for x in w]


def english_fail_count(w, *a, **k):
    tidy_calls[0] += 1
    k["status"].update(ok=False, english=False, fallback=True, why="translation failed")
    return [dict(x, w="HALO") for x in w]


brain.english_captions = english_fail_count
brain.translate_captions = no_translate
clip = cache_clip()
job = cache_job(clip, en)
jobs.render_one(job, clip, src_words)
check("a failed first render stores the failed caption status", clip["fixed_status"]["ok"], False)
check("...and holds", clip["lang_check"]["ok"], False)
before = tidy_calls[0]
jobs.render_one(job, clip, src_words)
check("a rerender reuses the failed cached words without pretending they are new", tidy_calls[0], before)
check("...and the hold is still there", (clip["caption_status"]["ok"], clip["lang_check"]["ok"]), (False, False))

tidy_calls[0] = 0
brain.english_captions = english_ok_count
brain.translate_captions = no_translate
clip = cache_clip()
job = cache_job(clip, en)
jobs.render_one(job, clip, src_words)
check("a successful first render stores the proven caption status", clip["fixed_status"]["ok"], True)
check("...and passes", clip["lang_check"]["ok"], True)
calls.clear()
before = tidy_calls[0]
jobs.render_one(job, clip, src_words)
check("a rerender reuses a proven cache", (tidy_calls[0], "translate" in calls), (before, False))
check("...and still passes", (clip["caption_status"]["ok"], clip["lang_check"]["ok"]), (True, True))

# old caches with no provenance are not trusted
brain.english_captions = english_ok_count
tidy_calls[0] = 0
clip = {"id": "legacy", "start": 1.0, "end": 19.0, "score": 80, "hook": "A heading", "title": "t",
        "description": "", "hashtags": [], "captions": True, "version": 1, "listen_error": "test",
        "look": {"cap": {"show": True}, "hook": {"show": True}},
        "fixed_for": [1.0, 19.0, "en2"], "fixed_words": [dict(x, w="HALO") for x in src_words]}
jobs.render_one(cache_job(clip, en), clip, src_words)
check("a fixed-words cache from before provenance is recomputed", tidy_calls[0] > 0, True)
check("...and does not pass silently", clip["caption_status"]["english"], True)

tidy_calls[0] = 0
clip = {"id": "legacy2", "start": 1.0, "end": 19.0, "score": 80, "hook": "A heading", "title": "t",
        "description": "", "hashtags": [], "captions": True, "version": 1, "listen_error": "test",
        "look": {"cap": {"show": True}, "hook": {"show": True}},
        "heard": {"a": 0.0, "b": 25.0, "lang": "en", "words": list(heard)},
        "trans_for": [1.0, 19.0, "en2", "es"],
        "trans_words": [{"w": w, "s": 1.0 + i, "e": 1.5 + i} for i, w in enumerate("hola amigos esto es una prueba".split())]}
brain.translate_captions = lambda w, *a, **k: (calls.append("translate"), ([dict(x, w="hola") for x in w], ""))[1]
calls.clear()
jobs.render_one(cache_job(clip, {"cap_lang": "es", "hook_lang": "en", "metadata_lang": "en"}), clip, src_words)
check("a translation cache from before provenance is not trusted", "translate" in calls, True)

# a translation call that echoes the source is not accepted as success either
def echo_translate(w, *a, **k):
    calls.append("translate")
    return [dict(x) for x in w], ""


brain.english_captions = lambda w, *a, **k: [dict(x) for x in w]
brain.translate_captions = echo_translate
c = render("id", en, source_words=src_words)
check("an unchanged caption translation holds the clip", (c["caption_status"]["ok"], c["caption_status"]["fallback"], c["lang_check"]["ok"]),
      (False, True, False))
check("...with the honest reason", c["caption_status"]["why"], "the caption translation failed")

short_words = [{"w": w, "s": 1.0 + i, "e": 1.5 + i} for i, w in enumerate("halo semua kawan".split())]
c = render("id", en, source_words=short_words)
check("a short echoed translation is held too", (c["caption_status"]["ok"], c["lang_check"]["ok"]), (False, False))

print("\nALL PASS" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
