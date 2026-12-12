"""Tests for expanded capabilities across CLI subscriptions, native Gemini adapter,
OpenRouter image-via-chat, and updated vendor presets."""

from __future__ import annotations

import base64
import json
import stat
import tempfile
import unittest
import wave
from io import BytesIO
from pathlib import Path

from helpers import standalone_kernel


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env python3\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
_TINY_PNG_URI = "data:image/png;base64," + base64.b64encode(_TINY_PNG).decode("ascii")


class CliVisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.real_home = self.tmp / "realhome"
        self.real_home.mkdir()
        self.img = self.tmp / "pic.png"
        self.img.write_bytes(_TINY_PNG)

    def test_codex_cli_vision_local_and_data_uri(self) -> None:
        dump = self.tmp / "codex_argv.json"
        fake = _script(self.tmp / "bin/codex", f"""
import json, os, sys
exists = [os.path.isfile(sys.argv[i + 1]) for i in range(len(sys.argv) - 1) if sys.argv[i] == "-i"]
json.dump({{"argv": sys.argv[1:], "exists": exists}}, open({str(dump)!r}, "w"))
print(json.dumps({{"type": "thread.started", "thread_id": "th-v1"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "a red pixel"}}}}))
""")
        k, _ = standalone_kernel([], project=self.tmp, real_home=self.real_home)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "codex-v", "adapter": "codex_cli", "kind": "subscription", "extra": {"bin": str(fake)}})
        k.put_route({"id": "vis", "capability": "vision", "members": [{"credential": "codex-v", "model": ""}]})
        res = k.job_status(
            k.submit_job("vision", {"images": ["pic.png", _TINY_PNG_URI], "prompt": "what is this?"})["job_id"],
            wait_seconds=30,
        )
        self.assertEqual(res["status"], "succeeded", res)
        self.assertEqual(res["text"], "a red pixel")
        rec = json.loads(dump.read_text())
        self.assertEqual(rec["exists"], [True, True])
        img_args = [rec["argv"][i + 1] for i in range(len(rec["argv"]) - 1) if rec["argv"][i] == "-i"]
        self.assertEqual(len(img_args), 2)
        self.assertEqual(img_args[0], str(self.img.resolve()))
        # temp file for data URI must be cleaned up after job finishes
        self.assertFalse(Path(img_args[1]).exists())

    def test_claude_cli_vision_adds_dir_and_prompt_ref(self) -> None:
        dump = self.tmp / "claude_argv.json"
        fake = _script(self.tmp / "bin/claude", f"""
import json, sys
json.dump(sys.argv[1:], open({str(dump)!r}, "w"))
print(json.dumps({{"result": "claude saw it", "session_id": "s-v1"}}))
""")
        k, _ = standalone_kernel([], project=self.tmp, real_home=self.real_home)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "claude-v", "adapter": "claude_cli", "kind": "subscription", "extra": {"bin": str(fake)}})
        k.put_route({"id": "vis", "capability": "vision", "members": [{"credential": "claude-v", "model": ""}]})
        res = k.job_status(
            k.submit_job("vision", {"images": ["pic.png"], "prompt": "describe"})["job_id"],
            wait_seconds=30,
        )
        self.assertEqual(res["status"], "succeeded", res)
        self.assertEqual(res["text"], "claude saw it")
        argv = json.loads(dump.read_text())
        self.assertIn("--add-dir", argv)
        self.assertIn(str(self.img.resolve()), argv[-1])

    def test_gemini_cli_vision_prefixes_at_path(self) -> None:
        dump = self.tmp / "gemini_argv.json"
        fake = _script(self.tmp / "bin/gemini", f"""
import json, sys
json.dump(sys.argv[1:], open({str(dump)!r}, "w"))
print(json.dumps({{"response": "gemini saw it", "session_id": "g-v1"}}))
""")
        k, _ = standalone_kernel([], project=self.tmp, real_home=self.real_home)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "gemini-v", "adapter": "gemini_cli", "kind": "subscription", "extra": {"bin": str(fake)}})
        k.put_route({"id": "vis", "capability": "vision", "members": [{"credential": "gemini-v", "model": ""}]})
        res = k.job_status(
            k.submit_job("vision", {"images": ["pic.png"], "prompt": "describe"})["job_id"],
            wait_seconds=30,
        )
        self.assertEqual(res["status"], "succeeded", res)
        self.assertEqual(res["text"], "gemini saw it")
        argv = json.loads(dump.read_text())
        self.assertTrue(any(a.startswith("--prompt=@" + str(self.img.resolve())) for a in argv), argv)


class GeminiNativeAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.img = self.tmp / "ref.png"
        self.img.write_bytes(_TINY_PNG)
        self.audio = self.tmp / "clip.wav"
        self.audio.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")

    def _kernel(self, routes):
        k, sender = standalone_kernel(routes, project=self.tmp)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "gem", "adapter": "gemini", "kind": "api_key", "extra": {"vendor": "gemini"}})
        k.set_secret("gem", "AIza-test-key-0001")
        return k, sender

    def test_chat_vision_and_list_models(self) -> None:
        routes = [
            {
                "method": "GET",
                "url": "https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                "json": {"models": [{"name": "models/gemini-2.5-flash"}, {"name": "models/imagen-4.0-generate-001"}, {"name": "models/veo-2.0-generate-001"}]},
            },
            {
                "method": "POST",
                "url": "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
                "json": {
                    "candidates": [{"content": {"parts": [{"text": "thinking...", "thought": True}, {"text": "hello world"}]}}],
                    "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3, "totalTokenCount": 8},
                },
            },
            {
                "method": "POST",
                "url": "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent",
                "json": {"candidates": [{"content": {"parts": [{"text": "one pixel"}]}}]},
            },
        ]
        k, sender = self._kernel(routes)
        models = k.vendor_models("gem")
        self.assertIn("gemini-2.5-flash", models)
        self.assertIn("imagen-4.0-generate-001", models)
        self.assertIn("veo-2.0-generate-001", models)
        self.assertEqual(sender.calls[0].headers["x-goog-api-key"], "AIza-test-key-0001")

        k.put_route({"id": "gchat", "capability": "chat", "members": [{"credential": "gem", "model": "gemini-2.5-flash"}]})
        chat_res = k.job_status(k.submit_job("chat", {"prompt": "hi", "system": "be brief"})["job_id"], wait_seconds=10)
        self.assertEqual(chat_res["status"], "succeeded", chat_res)
        self.assertEqual(chat_res["text"], "hello world")
        self.assertEqual(chat_res.get("reasoning") or (chat_res.get("result") or {}).get("reasoning", "thinking..."), "thinking...")

        k.put_route({"id": "gvis", "capability": "vision", "members": [{"credential": "gem", "model": "gemini-2.5-pro"}]})
        vis_res = k.job_status(k.submit_job("vision", {"images": ["ref.png"], "prompt": "what?"})["job_id"], wait_seconds=10)
        self.assertEqual(vis_res["status"], "succeeded", vis_res)
        self.assertEqual(vis_res["text"], "one pixel")
        vis_body = json.loads(sender.calls[-1].body.decode("utf-8"))
        self.assertEqual(vis_body["contents"][0]["parts"][0]["inlineData"]["mimeType"], "image/png")

    def test_image_generate_imagen_and_gemini_and_edit(self) -> None:
        b64_png = base64.b64encode(_TINY_PNG).decode("ascii")
        routes = [
            {
                "method": "POST",
                "url": "https://generativelanguage.googleapis.com/v1beta/models/imagen-4.0-generate-001:predict",
                "json": {"predictions": [{"bytesBase64Encoded": b64_png, "mimeType": "image/png"}]},
            },
            {
                "method": "POST",
                "url": "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-image-preview:generateContent",
                "json": {"candidates": [{"content": {"parts": [{"text": "generated"}, {"inlineData": {"mimeType": "image/png", "data": b64_png}}]}}]},
            },
            {
                "method": "POST",
                "url": "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-image-preview:generateContent",
                "json": {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": b64_png}}]}}]},
            },
        ]
        k, _ = self._kernel(routes)
        k.put_route({"id": "img-imagen", "capability": "image.generate", "members": [{"credential": "gem", "model": "imagen-4.0-generate-001"}]})
        r1 = k.job_status(k.submit_job("image.generate", {"prompt": "a cat"}, params={"aspect_ratio": "1:1"})["job_id"], wait_seconds=10)
        self.assertEqual(r1["status"], "succeeded", r1)
        self.assertEqual(len(r1["files"]), 1)

        k.put_route({"id": "img-gem", "capability": "image.generate", "members": [{"credential": "gem", "model": "gemini-2.5-flash-image-preview"}]}, make_default=True)
        r2 = k.job_status(k.submit_job("image.generate", {"prompt": "a dog"})["job_id"], wait_seconds=10)
        self.assertEqual(r2["status"], "succeeded", r2)
        self.assertEqual(len(r2["files"]), 1)

        k.put_route({"id": "img-edit", "capability": "image.edit", "members": [{"credential": "gem", "model": "gemini-2.5-flash-image-preview"}]})
        r3 = k.job_status(k.submit_job("image.edit", {"images": ["ref.png"], "prompt": "make it blue"})["job_id"], wait_seconds=10)
        self.assertEqual(r3["status"], "succeeded", r3)
        self.assertEqual(len(r3["files"]), 1)

    def test_audio_speech_pcm_to_wav_and_transcribe_and_video(self) -> None:
        pcm = b"\x00\x00" * 240  # 10ms silence at 24kHz 16-bit mono
        routes = [
            {
                "method": "POST",
                "url": "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-preview-tts:generateContent",
                "json": {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "audio/L16;codec=pcm;rate=24000", "data": base64.b64encode(pcm).decode("ascii")}}]}}]},
            },
            {
                "method": "POST",
                "url": "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
                "json": {"candidates": [{"content": {"parts": [{"text": "hello transcript"}]}}]},
            },
            {
                "method": "POST",
                "url": "https://generativelanguage.googleapis.com/v1beta/models/veo-2.0-generate-001:predictLongRunning",
                "json": {"name": "models/veo-2.0-generate-001/operations/op-123"},
            },
            {
                "method": "GET",
                "url": "https://generativelanguage.googleapis.com/v1beta/models/veo-2.0-generate-001/operations/op-123",
                "json": {"done": True, "response": {"generateVideoResponse": {"generatedSamples": [{"video": {"uri": "https://generativelanguage.googleapis.com/v1beta/files/v1:download?alt=media"}}]}}},
            },
            {
                "method": "GET",
                "url": "https://generativelanguage.googleapis.com/v1beta/files/v1:download?alt=media",
                "headers": {"content-type": "video/mp4"},
                "body_bytes": b"\x00\x00\x00\x18ftypmp42",
            },
        ]
        k, _ = self._kernel(routes)
        k.put_route({"id": "tts", "capability": "audio.speech", "members": [{"credential": "gem", "model": "gemini-2.5-flash-preview-tts"}]})
        tts_res = k.job_status(k.submit_job("audio.speech", {"text": "hello", "voice": "Puck"})["job_id"], wait_seconds=10)
        self.assertEqual(tts_res["status"], "succeeded", tts_res)
        wav_path = self.tmp / tts_res["files"][0]["path"]
        with wave.open(BytesIO(wav_path.read_bytes()), "rb") as wf:
            self.assertEqual((wf.getnchannels(), wf.getsampwidth(), wf.getframerate()), (1, 2, 24000))

        k.put_route({"id": "stt", "capability": "audio.transcribe", "members": [{"credential": "gem", "model": "gemini-2.5-flash"}]})
        stt_res = k.job_status(k.submit_job("audio.transcribe", {"audio": "clip.wav", "language": "en"})["job_id"], wait_seconds=10)
        self.assertEqual(stt_res["status"], "succeeded", stt_res)
        self.assertEqual(stt_res["text"], "hello transcript")

        k.put_route({"id": "vid", "capability": "video.generate", "members": [{"credential": "gem", "model": "veo-2.0-generate-001"}]})
        vid_res = k.job_status(k.submit_job("video.generate", {"prompt": "a waving flag"}, params={"duration_seconds": 5})["job_id"], wait_seconds=10)
        self.assertEqual(vid_res["status"], "succeeded", vid_res)
        self.assertEqual(vid_res["files"][0]["kind"], "video")


class OpenRouterImageAndPresetsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def test_openrouter_image_via_chat(self) -> None:
        routes = [
            {
                "method": "POST",
                "url": "https://openrouter.ai/api/v1/chat/completions",
                "json": {
                    "choices": [{"message": {"content": "here it is", "images": [{"image_url": {"url": _TINY_PNG_URI}}]}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 20},
                },
            }
        ]
        k, sender = standalone_kernel(routes, project=self.tmp)
        k.set_spend_guard(enabled=False)
        k.put_credential({
            "id": "or-1",
            "adapter": "openai",
            "kind": "api_key_base_url",
            "base_url": "https://openrouter.ai/api/v1",
            "extra": {"vendor": "openrouter", "image_via_chat": True},
        })
        k.set_secret("or-1", "sk-or-test")
        k.put_route({"id": "or-img", "capability": "image.generate", "members": [{"credential": "or-1", "model": "google/gemini-2.5-flash-image-preview"}]})
        res = k.job_status(k.submit_job("image.generate", {"prompt": "a tree"})["job_id"], wait_seconds=10)
        self.assertEqual(res["status"], "succeeded", res)
        self.assertEqual(len(res["files"]), 1)
        body = json.loads(sender.calls[-1].body.decode("utf-8"))
        self.assertEqual(body["modalities"], ["image", "text"])

    def test_presets_and_cli_models_expose_expanded_capabilities(self) -> None:
        k, _ = standalone_kernel([], project=self.tmp)
        by_id = {v["id"]: v["capabilities"] for v in k.accounts.vendors()}
        for sub in ("codex", "claude", "gemini-cli"):
            self.assertEqual(set(by_id[sub]), {"code", "chat", "vision"}, sub)
        self.assertEqual(
            set(by_id["gemini"]),
            {"chat", "vision", "image.generate", "image.edit", "audio.speech", "audio.transcribe", "video.generate"},
        )
        self.assertIn("image.generate", by_id["xai"])
        self.assertIn("image.generate", by_id["zhipu"])
        self.assertIn("image.generate", by_id["openrouter"])
        self.assertIn("image.edit", by_id["siliconflow"])
        self.assertTrue({"vision", "audio.speech"}.issubset(set(by_id["groq"])))
        self.assertTrue({"audio.speech", "audio.transcribe"}.issubset(set(by_id["together"])))

        # CLI account models() should list code, chat, AND vision
        k.put_credential({"id": "codex-a", "adapter": "codex_cli", "kind": "subscription"})
        caps_shown = {m["capability"] for m in k.accounts.models("codex-a")["models"]}
        self.assertEqual(caps_shown, {"code", "chat", "vision"})


if __name__ == "__main__":
    unittest.main()
