"""Live CPU-only Stage-1 draft preview during dictation and Stage-2 handoff."""

import json
import math
import os
import re
import secrets
import threading
import urllib.error
import urllib.request

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from . import audio
from . import api
from . import config
from . import ggml
from . import vad

WINDOW_SECONDS = 4.0
STEP_SECONDS = 1.2
MIN_WINDOW_SECONDS = 0.8
SILENCE_DB = -55.0
# Groq's free tier allows 10 requests per minute; 7-second pieces leave room
# for the final request. Unknown servers use the same limits.
API_MIN_SECONDS = 7
API_MAX_SECONDS = 10
API_FAST_MIN_SECONDS = 3
API_FAST_MAX_SECONDS = 6
API_STEP_SECONDS = 0.4
API_CUT_SECONDS = 0.1
API_PAUSE_WINDOWS = 3
API_MIN_DYNAMIC_DB = 4
API_END_SEARCH_SECONDS = 2
API_TIMEOUT = 15

_EDGE_PUNCT = re.compile(r"^[^\w]+|[^\w]+$", re.UNICODE)


def _norm_word(word):
    return _EDGE_PUNCT.sub("", word).lower()


def _pcm_rms_db(pcm):
    if len(pcm) < 2:
        return -120.0
    _, rms = audio.chunk_levels(pcm)
    if rms <= 0:
        return -120.0
    return 20.0 * math.log10(rms)


def _api_cut(levels, min_seconds, max_seconds):
    minimum = int(min_seconds / API_CUT_SECONDS)
    maximum = int(max_seconds / API_CUT_SECONDS)
    if len(levels) < minimum + API_PAUSE_WINDOWS:
        return 0
    stats = vad.analyse(levels, API_CUT_SECONDS)
    if stats["dynamic_db"] >= API_MIN_DYNAMIC_DB:
        quiet_db = (stats["noise_db"] + stats["speech_db"]) / 2
        for at in range(minimum, min(len(levels), maximum) - API_PAUSE_WINDOWS + 1):
            if all(vad.to_db(level) < quiet_db
                   for level in levels[at:at + API_PAUSE_WINDOWS]):
                return at + API_PAUSE_WINDOWS
    if len(levels) < maximum:
        return 0
    start = maximum - int(API_END_SEARCH_SECONDS / API_CUT_SECONDS)
    return min(range(start, maximum), key=levels.__getitem__) + 1


def _multipart_wav(fields, wav_bytes, filename="draft.wav"):
    boundary = f"----dikte-{secrets.token_hex(12)}"
    out = bytearray()
    for name, value in fields:
        out += f"--{boundary}\r\n".encode("utf-8")
        out += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
        out += f"{value}\r\n".encode("utf-8")
    out += f"--{boundary}\r\n".encode("utf-8")
    out += (
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: audio/wav\r\n\r\n"
    ).encode("utf-8")
    out += wav_bytes + b"\r\n"
    out += f"--{boundary}--\r\n".encode("utf-8")
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def transcribe_draft_bytes(wav_bytes, model, language="", prompt="", timeout=10.0):
    """Send in-memory WAV bytes to the local CPU draft whisper server."""
    with ggml.whisper_draft.busy():
        base_url = ggml.whisper_draft.serve()
        fields = [("model", model), ("response_format", "json")]
        if language and language != "auto":
            fields.append(("language", language))
        if prompt:
            fields.append(("prompt", prompt))
        body, ctype = _multipart_wav(fields, wav_bytes)
        req = urllib.request.Request(
            f"{base_url.rstrip('/')}/audio/transcriptions",
            data=body,
            headers={"Content-Type": ctype},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return str(payload.get("text") or "").strip()


class LocalAgreement:
    """Stabilize overlapping sliding-window transcripts with seam deduplication."""

    def __init__(self):
        self._words = []

    @property
    def text(self):
        return " ".join(self._words)

    def reset(self):
        self._words = []

    def update(self, window_text):
        """Merge a new sliding-window transcript into the accumulated draft."""
        incoming = [w for w in (window_text or "").split() if w]
        if not incoming:
            return self.text
        if not self._words:
            self._words = incoming
            return self.text

        norm_existing = [_norm_word(w) for w in self._words]
        norm_incoming = [_norm_word(w) for w in incoming]

        # Find the longest suffix of existing words matching a prefix of incoming.
        max_k = min(len(norm_existing), len(norm_incoming))
        overlap = 0
        for k in range(max_k, 0, -1):
            if norm_existing[-k:] == norm_incoming[:k]:
                overlap = k
                break

        if overlap > 0:
            if len(incoming[overlap - 1]) > len(self._words[-1]):
                self._words[-1] = incoming[overlap - 1]
            self._words.extend(incoming[overlap:])
        else:
            # Handle a window that is a strict subset of the existing tail.
            tail_len = len(norm_incoming)
            if len(norm_existing) >= tail_len:
                for start in range(len(norm_existing) - tail_len, -1, -1):
                    if norm_existing[start:start + tail_len] == norm_incoming:
                        return self.text
            self._words.extend(incoming)
        return self.text


class DraftPreviewController(QObject):
    """Single-flight live draft preview controller guarded by run_id."""

    preview_ready = pyqtSignal(int, str)

    def __init__(self, conf, parent=None):
        super().__init__(parent)
        self.conf = conf
        self._run_id = 0
        self._in_flight = False
        self._overlay = None
        self._recorder = None
        self._stabilizer = LocalAgreement()
        self._lock = threading.Lock()
        self._hosted = False
        self._aborter = None
        self._offset = 0
        self._parts = []
        self._hosted_active = False
        self._timer = QTimer(self)
        self._timer.setInterval(int(STEP_SECONDS * 1000))
        self._timer.timeout.connect(self._on_tick)
        self.preview_ready.connect(self._apply_preview)

    def start(self, recorder, overlay, run_id):
        self.cancel()
        hosted = (callable(getattr(self.conf, "api_draft_ready", None))
                  and self.conf.api_draft_ready())
        if not callable(getattr(self.conf, "local_draft_ready", None)):
            return
        if not hosted and not self.conf.local_draft_ready():
            return
        if getattr(overlay, "state", None) == "meeting":
            return
        if getattr(overlay, "state", None) == "meeting":
            return
        with self._lock:
            self._run_id = run_id
            self._recorder = recorder
            self._overlay = overlay
            self._in_flight = False
            self._stabilizer.reset()
            self._hosted = hosted
            self._hosted_active = hosted
            self._offset = 0
            self._parts = []
            self._aborter = api.Aborter() if hosted else None
            if hosted:
                self._target = self.conf.transcribe_target()
                self._api_limits = ((API_FAST_MIN_SECONDS, API_FAST_MAX_SECONDS)
                                    if self._target.provider in ("openai", "openrouter")
                                    and self._target.base_url.rstrip("/") == config.DEFAULTS[
                                        f"{self._target.provider}_base_url"].rstrip("/")
                                    else (API_MIN_SECONDS, API_MAX_SECONDS))
                self._language = self.conf["language"]
                self._silence_settings = (self.conf["silence_db"],
                                          self.conf["speech_margin_db"],
                                          self.conf["min_voiced_seconds"])
        self._timer.setInterval(int((API_STEP_SECONDS if hosted else STEP_SECONDS) * 1000))
        self._timer.start()

    def flush_on_stop(self, recorder, overlay, run_id):
        self._timer.stop()
        with self._lock:
            if self._run_id != run_id or self._overlay is None:
                return
            if self._hosted:
                self._hosted_active = False
                aborter = self._aborter
            else:
                aborter = None
        if aborter:
            aborter.abort()
            return
        self._dispatch(recorder, run_id, final_flush=True)

    def cancel(self):
        self._timer.stop()
        with self._lock:
            aborter = self._aborter
            self._aborter = None
            self._hosted_active = False
            self._run_id += 1
            self._recorder = None
            self._overlay = None
            self._in_flight = False
            self._stabilizer.reset()
        if aborter:
            aborter.abort()

    def _on_tick(self):
        with self._lock:
            run_id = self._run_id
            recorder = self._recorder
            hosted = self._hosted
        if recorder is None or getattr(recorder, "paused", False):
            return
        if hosted:
            self._dispatch_hosted(recorder, run_id)
            return
        self._dispatch(recorder, run_id, final_flush=False)

    def _dispatch_hosted(self, recorder, run_id):
        with self._lock:
            if self._run_id != run_id or not self._hosted_active or self._in_flight:
                return
            self._in_flight = True
            offset, aborter = self._offset, self._aborter
            target, language = self._target, self._language
            min_seconds, max_seconds = self._api_limits
            silence_db, margin_db, min_voiced = self._silence_settings

        def work():
            path = None
            try:
                size = int(max_seconds * audio.RATE * audio.SAMPLE_WIDTH * audio.CHANNELS)
                pcm = recorder.snapshot_pcm_from(offset, size)
                step = int(API_CUT_SECONDS * audio.RATE * audio.SAMPLE_WIDTH * audio.CHANNELS)
                levels = [audio.chunk_levels(pcm[at:at + step])[1]
                          for at in range(0, len(pcm) - step + 1, step)]
                windows = _api_cut(levels, min_seconds, max_seconds)
                if not windows:
                    return
                cut = windows * step
                with self._lock:
                    if self._run_id != run_id or not self._hosted_active:
                        return
                    self._offset += cut
                pcm = pcm[:cut]
                stats = vad.analyse(levels[:windows], API_CUT_SECONDS, margin_db)
                if vad.is_silent(stats, silence_db, margin_db, min_voiced):
                    return
                aborter.check()
                path = audio.write_wav(pcm)
                aborter.check()
                text = api.within(
                    API_TIMEOUT,
                    lambda child, _alive: api.transcribe(
                        target, path, language=language,
                        timeout=API_TIMEOUT, aborter=child),
                    parent=aborter,
                )
                with self._lock:
                    if self._run_id != run_id or not self._hosted_active:
                        return
                    self._parts.append(text)
                    text = " ".join(self._parts)
                self.preview_ready.emit(run_id, text)
            except Exception:
                with self._lock:
                    if self._run_id == run_id:
                        self._hosted_active = False
            finally:
                if path:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                with self._lock:
                    if self._run_id == run_id:
                        self._in_flight = False

        threading.Thread(target=work, daemon=True).start()

    def _dispatch(self, recorder, run_id, final_flush=False):
        if not callable(getattr(self.conf, "local_draft_ready", None)):
            return
        if not self.conf.local_draft_ready():
            return
        with self._lock:
            if self._run_id != run_id or (self._in_flight and not final_flush):
                return
            self._in_flight = True

        pcm, duration = recorder.snapshot_pcm(WINDOW_SECONDS)
        if duration < MIN_WINDOW_SECONDS or _pcm_rms_db(pcm) < SILENCE_DB:
            with self._lock:
                self._in_flight = False
            return

        wav_bytes = audio.pcm_to_wav_bytes(pcm)
        model = self.conf["local_draft_model"]
        language = self.conf["language"]
        prompt = self.conf.dictionary_hint() if hasattr(self.conf, "dictionary_hint") else ""

        def work():
            text = ""
            try:
                chunk = transcribe_draft_bytes(
                    wav_bytes, model, language=language, prompt=prompt
                )
                with self._lock:
                    if self._run_id != run_id:
                        return
                    text = self._stabilizer.update(chunk)
            except (OSError, ValueError, ggml.LocalError, urllib.error.URLError):
                return
            finally:
                with self._lock:
                    if self._run_id == run_id:
                        self._in_flight = False
            if text:
                self.preview_ready.emit(run_id, text)

        threading.Thread(target=work, daemon=True).start()

    def _apply_preview(self, run_id, text):
        with self._lock:
            if (self._run_id != run_id or self._overlay is None
                    or (self._hosted and not self._hosted_active)):
                return
            overlay = self._overlay
        try:
            overlay.set_preview(text)
        except RuntimeError:
            self.cancel()
