"""Hosted preview uses consecutive pieces and never owns the final request."""

import array
import itertools
import os
import threading
import time
import unittest
from unittest import mock

from PyQt6.QtWidgets import QApplication

from dikte import api, audio, config, draft, worker
from tests.support import (DikteTest, fake_urlopen, http_error, make_wav,
                           multipart_fields, silence, speech, tone, url_error)

_app = QApplication.instance() or QApplication([])


def room_voice(seconds):
    noise = array.array("h", tone(0.5, amplitude=260, freq=80))
    voice = array.array("h", silence(0.1) + tone(0.4))
    block = array.array("h", (a + b for a, b in zip(noise, voice))).tobytes()
    return (block * (int(seconds * 2) + 1))[:int(seconds * audio.RATE) * 2]


def levels(pcm):
    step = int(audio.RATE * draft.API_CUT_SECONDS) * audio.SAMPLE_WIDTH
    return [audio.chunk_levels(pcm[i:i + step])[1]
            for i in range(0, len(pcm) - step + 1, step)]


class ImmediateThread:
    def __init__(self, target, daemon=True):
        self.target = target

    def start(self):
        self.target()


class HostedDraft(DikteTest):
    def setUp(self):
        super().setUp()
        self.conf = self.config(transcribe_provider="groq", groq_api_key="test-key",
                                api_draft_preview=True, language="en",
                                cleanup_enabled=False, auto_paste=False,
                                skip_silent=False, filter_hallucinations=False)
        self.conf["transcribe_prompt"] = "special name"
        self.rec = audio.Recorder()
        self.pill = mock.Mock()
        self.pill.state = "recording"
        self.ctrl = draft.DraftPreviewController(self.conf)
        self.addCleanup(self.ctrl.cancel)
        self.ctrl.start(self.rec, self.pill, 1)

    def feed(self, pcm):
        with self.rec._lock:
            self.rec._buffer.extend(pcm)

    def tick(self):
        with mock.patch.object(draft.threading, "Thread", ImmediateThread), \
                mock.patch.object(api, "within",
                                  side_effect=lambda seconds, call, parent: call(parent, None)):
            self.ctrl._on_tick()

    def test_defaults_and_readiness(self):
        conf = self.config(transcribe_provider="groq", groq_api_key="key")
        self.assertFalse(conf["api_draft_preview"])
        self.assertFalse(conf.api_draft_ready())
        conf["api_draft_preview"] = True
        self.assertTrue(conf.api_draft_ready())
        conf["groq_api_key"] = ""
        self.assertFalse(conf.api_draft_ready())
        conf["transcribe_provider"] = "local"
        self.assertFalse(conf.api_draft_ready())
        conf["transcribe_provider"] = "custom"
        conf["transcribe_custom_preset"] = "other"
        conf["custom_base_url"] = "http://localhost:8000"
        self.assertTrue(conf.api_draft_ready())

    def test_cut_pause_and_limit(self):
        frame = audio.RATE * audio.SAMPLE_WIDTH * audio.CHANNELS
        pcm = room_voice(7.5) + silence(0.5) + room_voice(2)
        cut = draft._api_cut(levels(pcm), 7, 10) * frame // 10
        self.assertGreaterEqual(cut, int(7.5 * frame))
        self.assertLess(cut, 8 * frame)
        for minimum, maximum in ((3, 6), (7, 10)):
            self.assertEqual(draft._api_cut(levels(room_voice(maximum - 0.1)),
                                            minimum, maximum), 0)
            self.assertGreaterEqual(draft._api_cut(levels(room_voice(maximum)),
                                                   minimum, maximum),
                                    (maximum - 2) * 10)

    def test_provider_limits_pause_and_timer(self):
        pcm = room_voice(3.5) + silence(0.5) + room_voice(1)
        for provider, base_url, limits in (
                ("openai", config.DEFAULTS["openai_base_url"] + "/", (3, 6)),
                ("openrouter", config.DEFAULTS["openrouter_base_url"], (3, 6)),
                ("openai", "https://example.com/v1", (7, 10)),
                ("groq", config.DEFAULTS["groq_base_url"], (7, 10)),
                ("custom", "https://example.com/v1", (7, 10))):
            with self.subTest(provider=provider, base_url=base_url):
                target = mock.Mock(provider=provider, base_url=base_url)
                with mock.patch.object(self.conf, "transcribe_target", return_value=target):
                    self.ctrl.start(self.rec, self.pill, 1)
                self.assertEqual(self.ctrl._api_limits, limits)
                self.assertEqual(self.ctrl._timer.interval(), 400)
                self.rec._buffer = bytearray(pcm)
                with mock.patch.object(api, "transcribe", return_value="word") as send:
                    self.tick()
                self.assertEqual(send.call_count, int(limits == (3, 6)))
        with mock.patch.object(self.conf, "api_draft_ready", return_value=False), \
                mock.patch.object(self.conf, "local_draft_ready", return_value=True):
            self.ctrl.start(self.rec, self.pill, 2)
        self.assertEqual(self.ctrl._timer.interval(), 1200)

    def test_relative_pause_noise_and_short_dip(self):
        frame = audio.RATE * audio.SAMPLE_WIDTH
        room = tone(0.5, amplitude=260, freq=80)
        pcm = room_voice(7.5) + room + room_voice(2)
        cut = draft._api_cut(levels(pcm[:10 * frame]), 7, 10) * frame // 10
        self.assertGreaterEqual(cut, int(7.5 * frame))
        self.assertLessEqual(cut, 8 * frame)

        dip = room_voice(7.5) + room[:frame // 10] + room_voice(1)
        self.assertEqual(draft._api_cut(levels(dip), 7, 10), 0)
        soft = room_voice(7.5) + tone(0.3, amplitude=3200) + room_voice(1)
        self.assertEqual(draft._api_cut(levels(soft), 7, 10), 0)

        self.feed(tone(10, amplitude=260, freq=80))
        with mock.patch.object(api, "transcribe") as send:
            self.tick()
            send.assert_not_called()

    def test_silence_skipped_then_order_and_fields(self):
        self.feed(silence(10))
        with fake_urlopen({"text": "one"}, {"text": "two"}, {"text": "final"}) as calls:
            self.tick()
            self.assertEqual(calls, [])
            self.feed(room_voice(8) + silence(1) + room_voice(8) + silence(1))
            for _ in range(6):
                self.tick()
            self.assertEqual(len(calls), 2)
            wav = make_wav(self.path("final.wav"), speech(1))
            with mock.patch("dikte.paste.copy"):
                worker.Pipeline(self.conf)._work(wav, 1, [], ask=False,
                                                paste_override=False)
        self.assertEqual(self.pill.set_preview.call_args.args[0], "one two")
        fields, final = multipart_fields(calls[0]), multipart_fields(calls[2])
        self.assertEqual(fields["model"], self.conf["groq_transcribe_model"])
        self.assertEqual(fields["language"], "en")
        self.assertNotIn("prompt", fields)
        self.assertEqual(final["prompt"], "special name")
        self.assertEqual((calls[0].full_url, fields["model"], fields["language"]),
                         (calls[2].full_url, final["model"], final["language"]))
        for call in (calls[0], calls[2]):
            self.assertIn(b'name="file"; filename=', call.data)
            self.assertIn(b"RIFF", call.data)

    def test_sent_pieces_are_consecutive(self):
        for provider, seconds in itertools.product(("openrouter", "groq"), (10, 15, 23)):
            for pause in (False, True):
                with self.subTest(provider=provider, seconds=seconds, pause=pause):
                    with mock.patch.object(self.conf, "transcribe_target",
                                           return_value=mock.Mock(
                                               provider=provider,
                                               base_url=config.DEFAULTS[f"{provider}_base_url"])):
                        self.ctrl.start(self.rec, self.pill, 1)
                    data = room_voice(seconds)
                    if pause:
                        at = int(7.5 * audio.RATE * audio.SAMPLE_WIDTH)
                        data = data[:at] + silence(0.5) + data[at:]
                    self.rec._buffer = bytearray(data)
                    pieces = []
                    real = audio.write_wav

                    def save(pcm):
                        pieces.append(pcm)
                        return real(pcm)

                    with mock.patch.object(audio, "write_wav", side_effect=save), \
                            mock.patch.object(api, "transcribe", return_value="word"):
                        for _ in range(10):
                            before = self.ctrl._offset
                            self.tick()
                            if self.ctrl._offset == before:
                                break
                    self.assertTrue(pieces)
                    self.assertGreater(self.ctrl._offset, 0)
                    self.assertEqual(b"".join(pieces), data[:self.ctrl._offset])

    def test_no_overlap_and_stop(self):
        self.feed(room_voice(12))
        queued = []

        class QueuedThread:
            def __init__(self, target, daemon=True):
                self.target = target

            def start(self):
                queued.append(self.target)

        with mock.patch.object(draft.threading, "Thread", QueuedThread):
            self.ctrl._on_tick()
            self.ctrl._on_tick()
            self.assertEqual(len(queued), 1)
            self.ctrl.flush_on_stop(self.rec, self.pill, 1)
            self.assertFalse(self.ctrl._hosted_active)
            with mock.patch.object(api, "transcribe") as send:
                queued[0]()
                self.ctrl._on_tick()
                send.assert_not_called()
        self.assertTrue(self.ctrl._aborter.aborted)

    def test_stale_answer_dropped_and_temp_removed(self):
        self.feed(room_voice(10))
        paths = []
        emitted = []
        self.ctrl.preview_ready.connect(lambda *args: emitted.append(args))

        def answer(target, path, **kwargs):
            paths.append(path)
            self.ctrl.cancel()
            return "stale"

        with mock.patch.object(api, "transcribe", side_effect=answer):
            self.tick()
        self.pill.set_preview.assert_not_called()
        self.assertEqual(emitted, [])
        self.assertFalse(os.path.exists(paths[0]))

    def test_success_removes_file_and_pause_does_not_advance(self):
        self.feed(room_voice(10))
        paths = []

        def answer(target, path, **kwargs):
            paths.append(path)
            return "hello"

        self.rec.pause()
        with mock.patch.object(api, "transcribe", side_effect=answer):
            self.tick()
            self.assertEqual(self.ctrl._offset, 0)
            self.rec.pause(False)
            self.tick()
        self.assertEqual(self.pill.set_preview.call_args.args[0], "hello")
        self.assertFalse(os.path.exists(paths[0]))

    def test_abort_removes_file(self):
        self.feed(room_voice(10))
        paths = []

        def answer(target, path, **kwargs):
            paths.append(path)
            self.ctrl.flush_on_stop(self.rec, self.pill, 1)
            kwargs["aborter"].check()

        with mock.patch.object(api, "transcribe", side_effect=answer):
            self.tick()
        self.assertFalse(os.path.exists(paths[0]))
        self.pill.set_preview.assert_not_called()

    def test_real_worker_stop_aborts_without_waiting(self):
        self.feed(room_voice(10))
        entered, released = threading.Event(), threading.Event()
        self.addCleanup(released.set)
        threads, calls = [], []
        real_thread = threading.Thread

        def make_thread(*args, **kwargs):
            thread = real_thread(*args, **kwargs)
            if kwargs.get("target", lambda: None).__name__ == "work":
                threads.append(thread)
            return thread

        def answer(target, path, **kwargs):
            calls.append(path)
            with kwargs["aborter"].holding(released.set):
                entered.set()
                if not released.wait(3):
                    raise AssertionError("abort did not release request")
                kwargs["aborter"].check()

        with mock.patch.object(draft.threading, "Thread", side_effect=make_thread), \
                mock.patch.object(api, "transcribe", side_effect=answer):
            self.ctrl._on_tick()
            self.assertTrue(entered.wait(3))
            started = time.monotonic()
            self.ctrl.flush_on_stop(self.rec, self.pill, 1)
            self.assertLess(time.monotonic() - started, 1)
            self.assertTrue(released.is_set())
            threads[0].join(3)
            self.assertFalse(threads[0].is_alive())
            self.ctrl._on_tick()
            _app.processEvents()
        self.assertEqual(len(calls), 1)
        self.assertFalse(os.path.exists(calls[0]))
        self.pill.set_preview.assert_not_called()

    def test_old_worker_cannot_change_new_run(self):
        self.feed(room_voice(10))
        entered = [threading.Event(), threading.Event()]
        release = [threading.Event(), threading.Event()]
        self.addCleanup(release[0].set)
        self.addCleanup(release[1].set)
        threads, calls = [], []
        real_thread = threading.Thread

        def make_thread(*args, **kwargs):
            thread = real_thread(*args, **kwargs)
            threads.append(thread)
            return thread

        def answer(target, path, **kwargs):
            index = len(calls)
            calls.append(path)
            entered[index].set()
            if not release[index].wait(3):
                raise AssertionError("test did not release request")
            return "old" if index == 0 else "new"

        with mock.patch.object(draft.threading, "Thread", side_effect=make_thread), \
                mock.patch.object(api, "within",
                                  side_effect=lambda seconds, call, parent: call(parent, None)), \
                mock.patch.object(api, "transcribe", side_effect=answer):
            self.ctrl._on_tick()
            self.assertTrue(entered[0].wait(3))
            new_pill = mock.Mock(state="recording")
            self.ctrl.start(self.rec, new_pill, 2)
            self.ctrl._on_tick()
            self.assertTrue(entered[1].wait(3))
            before = self.ctrl._offset
            release[0].set()
            threads[0].join(3)
            self.assertFalse(threads[0].is_alive())
            _app.processEvents()
            self.assertEqual(self.ctrl._offset, before)
            self.assertEqual(self.ctrl._parts, [])
            self.assertTrue(self.ctrl._in_flight)
            new_pill.set_preview.assert_not_called()
            release[1].set()
            threads[1].join(3)
            self.assertFalse(threads[1].is_alive())

    def test_preview_uses_final_silence_settings_even_when_skip_is_off(self):
        self.conf["min_voiced_seconds"] = 20
        self.ctrl.start(self.rec, self.pill, 1)
        self.conf["min_voiced_seconds"] = 0
        self.feed(room_voice(10))
        with mock.patch.object(api, "transcribe") as send:
            self.tick()
            send.assert_not_called()

    def test_errors_are_isolated_and_temp_removed(self):
        for error in (http_error(429), url_error()):
            with self.subTest(error=type(error)):
                self.ctrl.start(self.rec, self.pill, 1)
                self.rec._buffer = bytearray(room_voice(10))
                paths = []
                real = audio.write_wav

                def save(pcm):
                    path = real(pcm)
                    paths.append(path)
                    return path

                with mock.patch.object(audio, "write_wav", side_effect=save), \
                        fake_urlopen(error) as calls:
                    self.tick()
                    self.assertFalse(self.ctrl._hosted_active)
                    self.feed(room_voice(10))
                    self.tick()
                    self.assertEqual(len(calls), 1)
                self.assertFalse(os.path.exists(paths[0]))
                wav = make_wav(self.path("final.wav"), speech(1))
                with fake_urlopen({"text": "final text"}), \
                        mock.patch("dikte.paste.copy"):
                    pipe = worker.Pipeline(self.conf)
                    finished = []
                    pipe.finished.connect(lambda *args: finished.append(args))
                    pipe._work(wav, 1, [], ask=False, paste_override=False)
                self.assertEqual(finished[0][1], "final text")


if __name__ == "__main__":
    unittest.main()
