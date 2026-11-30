"""In-page media playback: the chunked preview returns exactly the job's file."""

from __future__ import annotations

import base64
import io
import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path

from helpers import standalone_kernel

from mesh_kernel import api


def wav_bytes(seconds: float = 1.0) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(i / 3))) for i in range(int(8000 * seconds))))
    return buf.getvalue()


class MediaPreviewTests(unittest.TestCase):
    def test_chunks_reassemble_to_the_file_and_only_job_files(self) -> None:
        audio = wav_bytes(40)  # ~640 KB, several chunks with a small chunk size
        project = Path(tempfile.mkdtemp())
        k, _ = standalone_kernel([{"method": "POST", "url": "https://api.example-llm.test/v1/audio/speech", "body_bytes": audio,
                                   "headers": {"Content-Type": "audio/wav"}}], project=project)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "relay", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://api.example-llm.test"})
        k.set_secret("relay", "sk-test-not-real")
        k.put_route({"id": "v", "capability": "audio.speech", "members": [{"credential": "relay", "model": "tts"}]})
        done = k.job_status(k.submit_job("audio.speech", {"text": "hi", "format": "wav"}, output_dir="Audio")["job_id"], wait_seconds=20)
        self.assertEqual(done["status"], "succeeded", done)
        f = done["files"][0]
        self.assertEqual(f["kind"], "audio")
        old = api.MEDIA_CHUNK_BYTES
        api.MEDIA_CHUNK_BYTES = 100_000
        self.addCleanup(setattr, api, "MEDIA_CHUNK_BYTES", old)
        got, offset, n = b"", 0, 0
        while True:
            c = api.call_panel(k, "jobs.preview_chunk", {"job_id": done["job_id"], "path": f["path"], "offset": offset})
            got += base64.b64decode(c["b64"])
            offset += c["length"]
            n += 1
            if c["done"]:
                break
        self.assertEqual(got, (project / f["path"]).read_bytes())
        self.assertGreater(n, 5)
        self.assertTrue(c["mime"].startswith("audio/"))
        with self.assertRaises(Exception):
            api.call_panel(k, "jobs.preview_chunk", {"job_id": done["job_id"], "path": "../../etc/passwd", "offset": 0})
        api.MEDIA_MAX_BYTES, old_max = 10, api.MEDIA_MAX_BYTES
        self.addCleanup(setattr, api, "MEDIA_MAX_BYTES", old_max)
        self.assertTrue(api.call_panel(k, "jobs.preview_chunk", {"job_id": done["job_id"], "path": f["path"]})["too_large"])

    def test_dev_view_shim_reports_the_media_flag(self) -> None:
        shim = (Path(__file__).parent / "dev_view/shim.js").read_text()
        self.assertIn("capabilities: { media:", shim)
        app = (Path(__file__).resolve().parents[2] / "plugins/capability-mesh/view/js/app.js").read_text()
        self.assertIn("info.capabilities && info.capabilities.media", app)
        self.assertIn('panel("jobs.preview_chunk"', app)


if __name__ == "__main__":
    unittest.main()
