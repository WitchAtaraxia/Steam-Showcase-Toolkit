from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
import app
import media_engine as media


class ReleaseRegressionTests(unittest.TestCase):
    def test_audio_tail_does_not_extend_video_selection_and_tint_leaves_padding_black(self):
        with tempfile.TemporaryDirectory() as folder:
            clip = Path(folder) / "clip.mp4"
            subprocess.run([
                media.ffmpeg_exe(), "-v", "error", "-f", "lavfi", "-i", "color=c=white:s=128x64:r=10:d=1",
                "-f", "lavfi", "-i", "sine=d=4", "-c:v", "libx264", "-c:a", "aac", str(clip),
            ], check=True)
            self.assertAlmostEqual(media.probe_media(clip)["duration"], 1)
            body, meta = media.process_media(
                clip, "single", fps=10, frame_height=400, fit="contain",
                tint=media.tint_channels("#ff8acb", 40),
            )
            self.assertAlmostEqual(meta["duration"], 1)
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                with Image.open(io.BytesIO(archive.read("single.gif"))) as gif:
                    rgb = gif.convert("RGB")
                    black = rgb.getpixel((0, 0))
                    tinted = rgb.getpixel((315, 200))
            self.assertLess(max(black), 5)
            self.assertGreater(tinted[0] - tinted[1], 30)

    def test_collage_size_check_preserves_small_files_and_rejects_after_failed_fit(self):
        self.assertEqual(app._fit_collage_gif(b"unchanged", 9), b"unchanged")
        with mock.patch.object(app, "_fit_artwork_gifs", return_value=([b"smaller"], [0])):
            self.assertEqual(app._fit_collage_gif(b"oversized", 8), b"smaller")
        with mock.patch.object(app, "_fit_artwork_gifs", return_value=None):
            with self.assertRaisesRegex(app.CropError, "Reduce the canvas height"):
                app._fit_collage_gif(b"oversized", 8)

    def test_same_name_new_saves_return_one_success_and_one_conflict(self):
        with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server:
            saved = Path(folder)
            manifest_ready = threading.Barrier(2)
            validate = app._read_project_manifest

            def validate_before_commit(path):
                manifest = validate(path)
                manifest_ready.wait(timeout=5)
                return manifest

            def save_project(marker):
                header = json.dumps({
                    "version": 1, "format": app.PROJECT_FORMAT, "state": {"sections": []},
                    "media": [], "marker": marker,
                }).encode()
                body = app.PROJECT_MAGIC + len(header).to_bytes(4, "little") + header
                url = f"http://127.0.0.1:{server.server_port}/api/collage-project?name=Collision"
                try:
                    with urlopen(Request(url, data=body), timeout=10) as response:
                        return response.status, marker
                except HTTPError as exc:
                    exc.close()
                    return exc.code, marker

            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with mock.patch.object(app, "PROJECTS_DIR", saved), \
                     mock.patch.object(app, "_read_project_manifest", side_effect=validate_before_commit), \
                     ThreadPoolExecutor(max_workers=2) as pool:
                    responses = dict(pool.map(save_project, ("first tab", "second tab")))
            finally:
                server.shutdown()
                worker.join()
            self.assertEqual(set(responses), {200, 409})
            self.assertEqual(validate(saved / "Collision.sstcollage")["marker"], responses[200])
            self.assertEqual(list(saved.iterdir()), [saved / "Collision.sstcollage"])


if __name__ == "__main__":
    unittest.main()
