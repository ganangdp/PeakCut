"""The speech-to-text models, one per spoken language, each downloaded once.

English comes first and by itself, the first time it is needed (about 480 MB). The others are only downloaded when
someone asks for them, from Settings -> Speech models or when adding a video in that language. To add a language,
add a row to MODELS. NeMo transducers share the archive format. Indonesian uses Whisper with token timestamps.

A model is unpacked next to where it will live and moved into place only when it is whole, so a download that was
cut off can never leave half a model behind. When a model's fingerprint (SHA-256) is known, the downloaded file is
checked against it before anything is unpacked. (python -m studio.fetch_model [language] gets one ahead of time.)"""
import hashlib
import shutil
import ssl
import sys
import tarfile
import threading
import time
import urllib.request

from . import config, safe

_SHERPA = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
_WHISPER_SMALL = ("https://huggingface.co/Gaurox/frameshift-models/resolve/"
                  "2f9e84fbce8d803bdac0b152a143604810ecdd4d/whisper-small-onnx/")
# This decoder exports attention weights for token timestamps. The standard export can omit them.
_WHISPER_FILES = (
    ("small-encoder.onnx", "encoder.onnx", 409531196, "71d9d6c67dee3fd8c1cd4cc84f1d556740fa67060e419ce5afe1f6f6f9b5242b"),
    ("small-decoder.onnx", "decoder.onnx", 559275550, "cf7ca341970fca7eefefa17eb5cce4fc79ae10b86539f550c72e85065790d528"),
    ("small-tokens.txt", "tokens.txt", 866987, "febeed8e568f92d9ca984580bc2e6b605b867dc5ba4486f9646de381b44a8226"),
)

# language -> (name shown on the pages, the model's folder name, where it is downloaded from, size in MB, credit,
#              the archive's SHA-256 fingerprint, or "" when it is not checked)
# The folder name must also be the one folder inside the downloaded .tar.bz2.
MODELS = {
    "en": ("English", config.ASR_MODEL_NAME, _SHERPA + config.ASR_MODEL_NAME + ".tar.bz2", 480,
           "Parakeet TDT 0.6b v2 by NVIDIA (CC-BY-4.0)", ""),
    "ar": ("Arabic", config.ASR_MODEL_AR, config.ASR_MODEL_AR_URL, 107,
           "FastConformer Arabic by NVIDIA (CC-BY-4.0)", config.ASR_MODEL_AR_SHA256),
    "id": ("Indonesian", "sherpa-onnx-whisper-small-attention", _WHISPER_SMALL, 970,
           "Whisper Small by OpenAI (MIT), ONNX export by FrameShift", ""),
}
DEFAULT = "en"
WAIT = 60   # seconds of silence from the connection before giving up, so a stalled download cannot hang everything

_locks = {lang: threading.Lock() for lang in MODELS}
state = {lang: {"doing": False, "percent": 0, "error": ""} for lang in MODELS}


class WrongFile(Exception):
    """The downloaded file is not the one expected: its fingerprint does not match."""


def known(lang) -> bool:
    return lang in MODELS


def label(lang) -> str:
    return MODELS[lang][0] if lang in MODELS else str(lang)


def folder(lang: str = DEFAULT):
    return config.MODELS_DIR / MODELS[lang][1]


def ready(lang: str = DEFAULT) -> bool:
    """Is the whole model there?"""
    d = folder(lang)
    if lang == "id":
        return _whisper_complete(d)
    if not (d / "tokens.txt").is_file():
        return False
    return all(any(d.glob(f"{part}*.onnx")) for part in ("encoder", "decoder", "joiner"))


def status(lang: str) -> str:
    """'ready', 'downloading' or 'missing'."""
    return "ready" if ready(lang) else "downloading" if state[lang]["doing"] else "missing"


def ensure(lang: str = DEFAULT, start: bool = True) -> None:
    """Make sure the model is on this computer, downloading it if it is not. One download per language at a time:
    anything else that needs it meanwhile waits for it here. With start=False nothing new is downloaded: this only
    waits for a download that is already running, and says so if the model is not there."""
    if ready(lang):
        return
    if not start:
        while state[lang]["doing"] and not ready(lang):
            time.sleep(1)
        if ready(lang):
            return
        raise RuntimeError(f"{label(lang)} needs its speech model, which isn't on this computer yet. "
                           "Add it in Settings → Speech models (an admin can do this), then try again.")
    with _locks[lang]:
        if not ready(lang):
            _fetch(lang)


def _ssl_context() -> ssl.SSLContext:
    """Use the computer's own certificates and certifi's bundle too, so HTTPS works even when the system store is missing roots."""
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
    except (ImportError, OSError):
        pass
    return ctx


def _download(url, dest, st, downloaded=0, total=0, expected_size=None) -> str:
    """Save a model file and return its SHA-256."""
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=WAIT, context=_ssl_context()) as r, open(dest, "wb") as f:
        total, got = total or int(r.headers.get("Content-Length") or 0), 0
        while chunk := r.read(1 << 20):
            got += len(chunk)
            if expected_size is not None and got > expected_size:
                raise WrongFile(f"{dest.name} is larger than expected")
            f.write(chunk)
            digest.update(chunk)
            if total > 0:
                st["percent"] = min(99, (downloaded + got) * 100 // total)
        if expected_size is not None and got != expected_size:
            raise WrongFile(f"{dest.name} has the wrong size")
    return digest.hexdigest()


def _save(lang: str, dest) -> str:
    return _download(MODELS[lang][2], dest, state[lang])


def _whisper_complete(d) -> bool:
    try:
        return all((d / name).is_file() and (d / name).stat().st_size == size
                   for _, name, size, _ in _WHISPER_FILES)
    except FileNotFoundError:
        return False


def _save_whisper(part, st):
    part.mkdir()
    total = sum(size for _, _, size, _ in _WHISPER_FILES)
    downloaded = 0
    for remote, name, size, expected in _WHISPER_FILES:
        digest = _download(_WHISPER_SMALL + remote, part / name, st, downloaded, total, expected_size=size)
        if digest != expected:
            raise WrongFile(f"{name} has SHA-256 {digest}, expected {expected}")
        downloaded += size


def _fetch(lang: str):
    name, size, want = MODELS[lang][1], MODELS[lang][3], MODELS[lang][5]
    st = state[lang]
    st.update(doing=True, percent=0, error="")
    print(f"\n  Downloading the {label(lang)} speech model (one time, about {size} MB)...\n", flush=True)
    config.MODELS_DIR.mkdir(parents=True, exist_ok=True)
    tmp, part = config.MODELS_DIR / f"speech-model-{lang}.tar.bz2", config.MODELS_DIR / f"speech-model-{lang}.unpacking"
    try:
        shutil.rmtree(part, ignore_errors=True)
        got = part / name
        if lang == "id":
            part.mkdir()
            _save_whisper(got, st)
        else:
            got_sha = _save(lang, tmp)
            if want and got_sha != want:
                raise WrongFile(f"its fingerprint (SHA-256) is {got_sha}, but PeakCut expects {want}")
            part.mkdir()
            with tarfile.open(tmp, "r:bz2") as t:
                for m in t.getmembers():  # only plain files and folders that stay inside the unpacking folder
                    if (m.isfile() or m.isdir()) and not m.name.startswith(("/", "..")) and ".." not in m.name.split("/"):
                        t.extract(m, part)
            if not got.is_dir():
                raise OSError("the download did not contain the model")
        shutil.rmtree(folder(lang), ignore_errors=True)        # a half-finished one from before
        got.rename(folder(lang))
        st["percent"] = 100
        print(f"  {label(lang)} speech model ready.\n", flush=True)
    except WrongFile as e:
        st["error"] = f"The downloaded file is not the expected one: {e}."
        raise RuntimeError(f"PeakCut downloaded the {label(lang)} speech model, but the file is not the one it expects, "
                           "so it was not used: it may have been changed or damaged on the way. Nothing was unpacked. "
                           "Try again later. If a different download address was set (a mirror), it must hold the very "
                           f"same file. Details: {e}.") from e
    except Exception as e:  # noqa: BLE001
        st["error"] = safe.friendly(e, 200)
        raise RuntimeError(f"PeakCut couldn't download its {label(lang)} speech model (about {size} MB, needed once). "
                           "Check the internet connection and free disk space, then try again, or run "
                           f"python -m studio.fetch_model {lang} to see what goes wrong. What it reported: {st['error']}") from e
    finally:
        st["doing"] = False
        tmp.unlink(missing_ok=True)
        shutil.rmtree(part, ignore_errors=True)


def start(lang: str) -> None:
    """Begin downloading in the background (from the pages); progress is in state[lang]."""
    if ready(lang) or state[lang]["doing"]:
        return
    state[lang].update(doing=True, percent=0, error="")    # shown as downloading straight away

    def run():
        try:
            with _locks[lang]:
                if not ready(lang):
                    _fetch(lang)
        except Exception:  # noqa: BLE001 - the reason is kept in state[lang]["error"]
            pass
        finally:
            state[lang]["doing"] = False
    threading.Thread(target=run, daemon=True, name=f"fetch-{lang}").start()


def remove(lang: str) -> None:
    """Delete a downloaded model to free the space. English stays: it is what PeakCut uses by default."""
    from . import transcribe
    if lang == DEFAULT:
        raise ValueError("The English speech model is always kept.")
    with _locks[lang]:
        if state[lang]["doing"]:
            raise RuntimeError(f"The {label(lang)} speech model is still downloading.")
        if not transcribe.unload(lang):
            raise RuntimeError(f"The {label(lang)} speech model is being used right now. Try again when the videos "
                               "in that language are done.")
        try:
            shutil.rmtree(folder(lang))
        except FileNotFoundError:
            pass
        except OSError as e:
            raise RuntimeError(f"Couldn't delete the {label(lang)} speech model: {e}") from e
        state[lang].update(percent=0, error="")


def main():
    lang = sys.argv[1] if len(sys.argv) > 1 else DEFAULT
    if lang not in MODELS:
        raise SystemExit(f"Unknown language {lang!r}. Known: {', '.join(MODELS)}")
    if ready(lang):
        print(f"{label(lang)} speech model already present.")
        return
    ensure(lang)


if __name__ == "__main__":
    main()
