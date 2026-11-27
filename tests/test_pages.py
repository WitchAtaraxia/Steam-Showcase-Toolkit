from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image, ImageCms, ImageDraw


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))
import app  # noqa: E402
import media_engine  # noqa: E402


def available_ffmpeg() -> str | None:
    try:
        return media_engine.ffmpeg_exe()
    except media_engine.MediaError:
        pass
    for candidate in (
        Path(r"C:\Program Files\feedback\current\resources\bin\ffmpeg.exe"),
        Path(r"C:\Program Files\Shutter Encoder\app\Library\ffmpeg.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("ffmpeg")


class MediaQualityPolicyTests(unittest.TestCase):
    def test_matrix_parser_does_not_confuse_bt709_primaries_with_bt601_matrix(self):
        text = "Video: h264, yuv420p(tv, smpte170m/bt709/bt709, progressive), 480x644"
        self.assertEqual(media_engine._explicit_color_matrix(text), "bt601")

    def test_matrix_parser_keeps_explicit_bt709_matrix(self):
        text = "Video: h264, yuv420p(tv, bt709/bt709/bt709, progressive), 1920x1080"
        self.assertEqual(media_engine._explicit_color_matrix(text), "bt709")

    def test_protect_colors_reaches_eight_fps_and_prefers_real_palette_depth(self):
        self.assertEqual(media_engine._fps_ladder(24, True)[-1], 8.0)
        self.assertIn(12.0, media_engine._fps_ladder(50, True))
        canvas = (613, 345)
        smoother = {"colors": 44, "canvas": canvas}
        cleaner = {"colors": 60, "canvas": canvas}
        self.assertGreater(
            media_engine._fallback_score(cleaner, 8, 24, canvas),
            media_engine._fallback_score(smoother, 10, 24, canvas),
        )
        self.assertGreater(
            media_engine._fallback_score({"colors": 256, "canvas": canvas}, 20, 30, canvas),
            media_engine._fallback_score({"colors": 160, "canvas": canvas}, 30, 30, canvas),
        )
        self.assertTrue(media_engine._protect_local_probe_allowed((613, 1090), 36))
        self.assertFalse(media_engine._protect_local_probe_allowed((613, 1090), 60))

    def test_hdr_rejected_and_anamorphic_video_allowed_for_normalization(self):
        with self.assertRaisesRegex(media_engine.MediaError, "HDR/BT.2020"):
            media_engine._validate_video_color_and_pixels(
                "Video: h264, yuv420p(tv, bt2020nc/bt2020/smpte2084), 1920x1080"
            )
        media_engine._validate_video_color_and_pixels(
            "Video: h264, yuv420p, 320x240 [SAR 2:1 DAR 8:3]"
        )

    def test_probe_prefers_display_dimensions_after_video_rotation(self):
        def frames():
            yield {
                "source_size": (320, 240), "size": (240, 320), "fps": 30,
                "duration": 1, "pix_fmt": "yuv420p", "codec": "h264",
            }

        with mock.patch.object(media_engine.imageio_ffmpeg, "read_frames", return_value=frames()), \
             mock.patch.object(media_engine, "_video_metadata_text", return_value=""):
            info = media_engine.probe_media(Path("rotated.mp4"))
        self.assertEqual((info["width"], info["height"]), (240, 320))


class PagesTests(unittest.TestCase):
    def test_default_steam_limit_is_five_mib_everywhere(self):
        expected = 5 * 1024 * 1024
        self.assertEqual(app.STEAM_LIMIT, expected)
        self.assertEqual(media_engine.STEAM_LIMIT, expected)
        self.assertNotIn('limitInput', (ROOT / "runtime/web/index.html").read_text(encoding="utf-8"))
        self.assertEqual(app.Handler._qint({}, "limit", app.STEAM_LIMIT), 5_242_880)
        self.assertNotIn('limitInput', (ROOT / "runtime/web/app.js").read_text(encoding="utf-8"))
        self.assertIn('?limit=5242880', (ROOT / "runtime/web/collage.html").read_text(encoding="utf-8"))

    def test_windows_reserved_project_name_is_made_safe(self):
        self.assertEqual(app._project_filename("CON"), "_CON.sstcollage")
        self.assertEqual(app._project_filename("CON.txt"), "_CON.txt.sstcollage")
        self.assertEqual(app._project_filename("NUL.backup"), "_NUL.backup.sstcollage")
        self.assertEqual(app._safe_source_stem("COM1.gif"), "_COM1")

    def test_optimize_transcodes_small_webp_and_bmp_to_steam_formats(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for extension, format_name in ((".webp", "WEBP"), (".bmp", "BMP")):
                path = root / f"small{extension}"
                Image.new("RGB", (80, 60), (180, 90, 45)).save(path, format_name)
                data, meta = app.process_static_image(path, "optimize")
                self.assertEqual(meta["output_names"], ["image.png"])
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    output = archive.read("image.png")
                self.assertTrue(output.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_profiled_static_image_is_converted_through_icc(self):
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "profiled.jpg"
            image = Image.new("RGB", (613, 300), (120, 80, 45))
            image.save(path, "JPEG", quality=95, icc_profile=profile)
            image.close()
            real = app.ImageCms.profileToProfile
            with mock.patch.object(app.ImageCms, "profileToProfile", wraps=real) as conversion:
                app.process_static_image(path, "artwork")
            self.assertTrue(conversion.called)

    def test_transparent_showcase_gif_keeps_alpha_and_disposal(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "transparent.gif"
            palette = [0, 0, 0, 220, 40, 50] + [0, 0, 0] * 254
            frames = []
            for offset in (40, 180):
                frame = Image.new("P", (613, 300), 0)
                frame.putpalette(palette)
                ImageDraw.Draw(frame).rectangle((offset, 80, offset + 80, 180), fill=1)
                frames.append(frame)
            frames[0].save(
                path, "GIF", save_all=True, append_images=frames[1:], duration=100,
                loop=0, transparency=0, disposal=2,
            )
            for frame in frames:
                frame.close()
            data, meta = app.process_gif(path, "artwork")
            self.assertFalse(meta["exact"])
            self.assertTrue(meta["transparent"])
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                gif_data = archive.read("1.gif")
            if gif_data.endswith(b"\x21"):
                gif_data = gif_data[:-1] + b"\x3b"
            with Image.open(io.BytesIO(gif_data)) as output:
                self.assertEqual(output.info.get("transparency"), 0)
                output.seek(0)
                self.assertEqual(output.convert("RGBA").getpixel((0, 0))[3], 0)
                output.seek(1)
                self.assertEqual(output.convert("RGBA").getpixel((50, 100))[3], 0)

    def test_unused_gif_transparency_slot_is_not_visible_transparency(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "opaque-with-transparency-slot.gif"
            frame = Image.new("P", (32, 24), 1)
            frame.putpalette([0, 0, 0, 80, 120, 180] + [0, 0, 0] * 254)
            frame.save(path, "GIF", transparency=0)
            frame.close()
            self.assertFalse(app._inspect_gif(path)["transparent"])

    def test_toolkit_can_reopen_its_steam_patched_gif(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "patched.gif"
            frames = [Image.new("RGB", (8, 6), color) for color in ("red", "blue")]
            stream = io.BytesIO()
            frames[0].save(stream, "GIF", save_all=True, append_images=frames[1:], duration=50, loop=0)
            for frame in frames:
                frame.close()
            path.write_bytes(app._steam_patch(stream.getvalue()))
            self.assertEqual(app._inspect_gif(path)["frame_count"], 2)
            decoded, durations, loop = app._render_source_frames(path)
            try:
                self.assertEqual((len(decoded), durations, loop), (2, [50, 50], 0))
            finally:
                app._close_frames(decoded)

    def test_animated_webp_is_not_silently_flattened(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "animated.webp"
            frames = [Image.new("RGB", (8, 6), color) for color in ("red", "blue")]
            try:
                frames[0].save(path, "WEBP", save_all=True, append_images=frames[1:], duration=50, loop=0)
            except OSError as exc:
                self.skipTest(f"Animated WebP unavailable: {exc}")
            finally:
                for frame in frames:
                    frame.close()
            with self.assertRaisesRegex(app.CropError, "Animated WebP/APNG"):
                app._probe_static_image(path)

    def test_health_reports_one_canonical_version(self):
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        app._configure_local_lifecycle(server, False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{server.server_address[1]}/api/health", timeout=5,
            ) as response:
                body = json.loads(response.read())
                self.assertIn(f"SteamShowcaseToolkit/{app.APP_VERSION}", response.headers["Server"])
            self.assertEqual(body, {"ok": True, "version": app.APP_VERSION})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_foreign_origin_and_host_cannot_access_local_projects(self):
        original_projects = app.PROJECTS_DIR
        with tempfile.TemporaryDirectory() as td:
            app.PROJECTS_DIR = Path(td)
            server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
            app._configure_local_lifecycle(server, False)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                manifest = json.dumps({
                    "format": app.PROJECT_FORMAT,
                    "version": 1,
                    "state": {"sections": []},
                    "media": [],
                }, separators=(",", ":")).encode()
                payload = app.PROJECT_MAGIC + len(manifest).to_bytes(4, "little") + manifest
                port = server.server_address[1]
                allowed = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/collage-project?name=allowed&overwrite=1",
                    data=payload,
                    method="POST",
                    headers={"Origin": f"http://127.0.0.1:{port}"},
                )
                with urllib.request.urlopen(allowed, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                self.assertTrue((Path(td) / "allowed.sstcollage").exists())
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/collage-projects", timeout=5,
                ) as response:
                    self.assertEqual(response.status, 200)
                hostile_read = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/collage-projects",
                    headers={"Host": "attacker.example"},
                )
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(hostile_read, timeout=5)
                self.assertEqual(caught.exception.code, 403)
                caught.exception.close()
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/collage-project?name=blocked&overwrite=1",
                    data=payload,
                    method="POST",
                    headers={"Origin": "https://attacker.example", "Host": "attacker.example"},
                )
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request, timeout=5)
                self.assertEqual(caught.exception.code, 403)
                caught.exception.close()
                self.assertFalse((Path(td) / "blocked.sstcollage").exists())
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                app.PROJECTS_DIR = original_projects

    def test_pages_encoder_preserves_canvas_and_exact_delays(self):
        ffmpeg = available_ffmpeg()
        if not ffmpeg:
            self.skipTest("FFmpeg is unavailable")
        original_resolver = app.ffmpeg_exe
        app.ffmpeg_exe = lambda: ffmpeg
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                paths = []
                for page_index in range(2):
                    image = Image.new("RGB", (96, 80))
                    image.putdata([
                        ((x * 17 + page_index * 41) % 256, (y * 29) % 256, ((x + y) * 11) % 256)
                        for y in range(80) for x in range(96)
                    ])
                    path = root / f"page-{page_index}.png"
                    image.save(path)
                    image.close()
                    paths.append(path)

                data, meta = app._encode_collage_pages_gif(paths, [20, 35])
                self.assertEqual((meta["width"], meta["height"]), (96, 80))
                with Image.open(io.BytesIO(data)) as gif:
                    self.assertEqual(gif.size, (96, 80))
                    self.assertEqual(gif.n_frames, 2)
                    durations = []
                    for frame_index in range(gif.n_frames):
                        gif.seek(frame_index)
                        durations.append(gif.info.get("duration"))
                    self.assertEqual(durations, [200, 350])
        finally:
            app.ffmpeg_exe = original_resolver

    def test_project_manifest_must_be_an_object(self):
        raw = b"[]"
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "bad.sstcollage"
            path.write_bytes(app.PROJECT_MAGIC + len(raw).to_bytes(4, "little") + raw)
            with self.assertRaisesRegex(app.CropError, "manifest is invalid"):
                app._read_project_manifest(path)

    def test_pages_http_manifest_must_be_an_object(self):
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        app._configure_local_lifecycle(server, False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            manifest = b"[]"
            payload = app.COLLAGE_PAGES_MAGIC + len(manifest).to_bytes(4, "little") + manifest
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/api/collage-pages-gif",
                data=payload,
                method="POST",
                headers={"Content-Type": "application/x-steam-showcase-pages"},
            )
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(caught.exception.code, 400)
            body = json.loads(caught.exception.read())
            caught.exception.close()
            self.assertIn("manifest", body["error"].lower())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_pages_http_encodes_and_reports_actual_dimensions(self):
        ffmpeg = available_ffmpeg()
        if not ffmpeg:
            self.skipTest("FFmpeg is unavailable")
        original_resolver = app.ffmpeg_exe
        app.ffmpeg_exe = lambda: ffmpeg
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        app._configure_local_lifecycle(server, False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            pngs = []
            for color in ((35, 70, 130), (180, 95, 25)):
                image = Image.new("RGB", (72, 54), color)
                stream = io.BytesIO()
                image.save(stream, "PNG")
                image.close()
                pngs.append(stream.getvalue())
            manifest = json.dumps({
                "version": 1,
                "pages": [
                    {"length": len(pngs[0]), "holdCs": 20},
                    {"length": len(pngs[1]), "holdCs": 35},
                ],
            }, separators=(",", ":")).encode()
            payload = app.COLLAGE_PAGES_MAGIC + len(manifest).to_bytes(4, "little") + manifest + b"".join(pngs)
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/api/collage-pages-gif",
                data=payload,
                method="POST",
                headers={"Content-Type": "application/x-steam-showcase-pages"},
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                self.assertEqual(response.headers["X-SST-Width"], "72")
                self.assertEqual(response.headers["X-SST-Height"], "54")
                data = response.read()
            with Image.open(io.BytesIO(data)) as gif:
                self.assertEqual(gif.size, (72, 54))
                self.assertEqual(gif.n_frames, 2)
                self.assertEqual([
                    (gif.seek(i), gif.info.get("duration"))[1]
                    for i in range(gif.n_frames)
                ], [200, 350])
        finally:
            app.ffmpeg_exe = original_resolver
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_guide_worker_timeout_is_reported(self):
        with mock.patch.object(
            app.subprocess, "run",
            side_effect=app.subprocess.TimeoutExpired(["worker"], 300),
        ):
            with self.assertRaisesRegex(app.CropError, "Guide probe worker timed out"):
                app._run_guide_subprocess(["worker"], "Guide probe worker")


if __name__ == "__main__":
    unittest.main()
