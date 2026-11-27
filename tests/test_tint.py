import argparse
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
import app
import media_engine as engine


class TintTests(unittest.TestCase):
    def tinted(self, raw, gains):
        data = bytearray(raw)
        engine.tint_gif(data, gains)
        return bytes(data)

    def gif(self):
        frames = [Image.new('P', (16, 10), i) for i in (1, 2)]
        for frame in frames:
            frame.putpalette([0, 0, 0, 240, 200, 160, 100, 180, 240] + [0] * 759)
            frame.putpixel((0, 0), 0)
        output = io.BytesIO()
        frames[0].save(output, format='GIF', save_all=True, append_images=frames[1:],
                       duration=[40, 90], loop=2, transparency=0, disposal=2, optimize=False)
        for frame in frames:
            frame.close()
        return output.getvalue()

    def test_validation_and_off_is_unchanged(self):
        raw = self.gif()
        self.assertEqual(self.tinted(raw, engine.tint_channels('#ff8acb', 0)), raw)
        self.assertEqual(engine.tint_channels('#ffffff', 100), (0, 1, 1, 1))
        for color, strength in [('#fff', 20), ('red', 10), ('#gg0011', 5), ('#ff0000', -1),
                                ('#ff0000', 101), ('#ff0000', float('nan')), ('#ff0000', float('inf'))]:
            with self.subTest(color=color, strength=strength), self.assertRaises(engine.MediaError):
                engine.tint_channels(color, strength)

    def test_gif_tables_preserve_pixels_alpha_timing_and_compressed_data(self):
        raw = self.gif()
        gains = engine.tint_channels('#ff80cc', 35)
        result = self.tinted(raw, gains)
        self.assertEqual(len(raw), len(result))
        with Image.open(io.BytesIO(raw)) as before, Image.open(io.BytesIO(result)) as after:
            self.assertEqual(after.n_frames, 2)
            self.assertEqual(after.info['loop'], 2)
            for n in range(2):
                before.seek(n); after.seek(n)
                start = before.tile[0][2]
                self.assertEqual(after.tile[0][2], start)
                end = start
                while raw[end]:
                    end += 1 + raw[end]
                self.assertEqual(raw[start:end+1], result[start:end+1], 'Compressed image sub-blocks stay byte-identical')
                self.assertEqual(after.info['duration'], [40, 90][n])
                a = before.convert('RGBA'); b = after.convert('RGBA')
                self.assertEqual(a.getchannel('A').tobytes(), b.getchannel('A').tobytes())
                for y in range(a.height):
                    for x in range(a.width):
                        source, tinted = a.getpixel((x, y)), b.getpixel((x, y))
                        self.assertEqual(tinted[:3], tuple(int(v*gains[0]+255*offset+.5) for v, offset in zip(source[:3], gains[1:])))
        patched = raw[:-1] + b'!'
        self.assertEqual(self.tinted(patched, gains), result[:-1] + b'!')
        for bad in (b'bad', raw[:14], raw[:-3], raw[:-1] + b'\x21\xf9'):
            with self.subTest(size=len(bad)), self.assertRaises(engine.MediaError):
                self.tinted(bad, gains)

    def test_static_optimize_applies_tint_instead_of_passthrough_and_preserves_alpha(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'source.png'
            Image.new('RGBA', (20, 12), (240, 200, 160, 77)).save(path)
            gains = engine.tint_channels('#ff80cc', 35)
            data, meta = app.process_static_image(path, 'optimize', tint=gains)
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                with Image.open(io.BytesIO(archive.read('image.png'))) as image:
                    self.assertEqual(image.getpixel((2, 2)), (245, 175, 175, 77))
            self.assertFalse(meta['exact'])

    def test_api_gif_tints_before_legacy_and_framed_routes_and_rejects_bad_input(self):
        server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        raw = self.gif()
        seen = []

        def capture(path, *args, **kwargs):
            seen.append(path.read_bytes())
            return b'zip', {'quality_mode': 'GIF'}

        try:
            base = f'http://127.0.0.1:{server.server_address[1]}/api/process?'
            for mode in ('optimize', 'single'):
                query = urllib.parse.urlencode(dict(filename='input.gif', mode=mode, tint_color='#ff80cc', tint_strength=35))
                with mock.patch.object(app, '_legacy_gif_subprocess', side_effect=capture), \
                     mock.patch.object(app, '_framed_gif_subprocess', side_effect=capture):
                    with urllib.request.urlopen(urllib.request.Request(base+query, data=raw)) as response:
                        self.assertEqual(response.read(), b'zip')
                        meta = json.loads(urllib.parse.unquote(response.headers['X-Crop-Meta']))
                        self.assertEqual(meta['tint_strength'], 35)
                self.assertEqual(seen[-1], self.tinted(raw, engine.tint_channels('#ff80cc', 35)))
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(base+'filename=input.gif&tint_strength=101', data=raw))
            self.assertEqual(error.exception.code, 422)
            error.exception.close()
        finally:
            server.shutdown(); server.server_close()

    def test_cli_gif_never_changes_original(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'source.gif'; raw = self.gif(); path.write_bytes(raw)
            args = argparse.Namespace(input=str(path), mode='optimize', output=None,
                                      tint_color='#ff80cc', tint_strength=35)
            with mock.patch.object(app, '_cli_process') as process:
                app.cli_process(args)
                copied, gains = process.call_args.args
                self.assertNotEqual(copied.input, str(path))
                self.assertEqual(copied.output, str(path.with_name('source_optimize_steam_ready.zip')))
                self.assertEqual(gains, engine.tint_channels('#ff80cc', 35))
            self.assertEqual(path.read_bytes(), raw)

    def test_video_and_smooth_loop_apply_tint_once_with_synchronized_cuts(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'source.mkv'
            raw = bytes((240, 200, 160)) * (64 * 40 * 12)
            subprocess.run([engine.ffmpeg_exe(), '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24',
                            '-s', '64x40', '-r', '24', '-i', '-', '-c:v', 'ffv1', '-pix_fmt', 'bgr0',
                            str(source)], input=raw, check=True)
            for blend in (0, .125):
                data, meta = engine.process_media(source, 'artwork', 5_000_000, fps=24, end=.5,
                                                 loop_blend=blend, tint=engine.tint_channels('#ff80cc', 35))
                clocks = []
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    self.assertEqual(len(archive.namelist()), 2)
                    for name in archive.namelist():
                        gif = archive.read(name)
                        self.assertLess(len(gif), 5_000_000)
                        with Image.open(io.BytesIO(gif[:-1] + b';')) as image:
                            pixel = image.convert('RGB').getpixel((10, 10))
                            for a, b in zip(pixel, (245, 175, 175)):
                                self.assertLessEqual(abs(a-b), 1)
                            clock = []
                            for i in range(image.n_frames):
                                image.seek(i); clock.append(image.info['duration'])
                            clocks.append(clock)
                self.assertEqual(clocks[0], clocks[1])
                self.assertEqual(meta['fps'], 24)


if __name__ == '__main__':
    unittest.main()
