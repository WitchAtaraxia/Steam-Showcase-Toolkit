import io
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
import zipfile

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
import app
import media_engine as engine


class SingleTests(unittest.TestCase):
    def check_output(self, data, expected_size, delays=None):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertEqual(len(z.namelist()), 1)
            raw = z.read(z.namelist()[0])
        self.assertLess(len(raw), 5_000_000)
        if raw.startswith(b'GIF'):
            raw = raw[:-1] + b';'
        with Image.open(io.BytesIO(raw)) as im:
            self.assertEqual(im.size, expected_size)
            if delays:
                actual = []
                for n in range(im.n_frames):
                    im.seek(n)
                    actual.append(im.info['duration'])
                self.assertEqual(actual, delays)
                self.assertEqual(im.info['loop'], 2)

    def test_geometry_is_proportional_and_fixed(self):
        for width, height in [(1920, 1080), (480, 644), (80, 100)]:
            canvas = engine._canvas_start_size({'width': width, 'height': height}, 'single', 0, 'cover')
            self.assertEqual(canvas, (630, round(630 * height / width)))
            self.assertEqual(engine._minimum_size(canvas, 'single', 0), canvas)
            self.assertEqual(engine.geometry_for('single', *canvas)['boxes'], [(0, 0, *canvas)])

    def test_gif_worker_preserves_variable_timing_and_loop(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'input.gif'
            frames = []
            for x in [0, 20, 40]:
                frame = Image.new('RGB', (80, 100), 'navy')
                ImageDraw.Draw(frame).rectangle((x, 10, x + 20, 50), fill='yellow')
                frames.append(frame)
            frames[0].save(source, save_all=True, append_images=frames[1:], duration=[40, 80, 120], loop=2)
            data, meta = app._framed_gif_subprocess(source, 'single', 5_000_000, frame_height=700, zoom=2)
            self.check_output(data, (630, 700), [40, 80, 120])
            self.assertEqual(meta['output_names'], ['single.gif'])
            self.assertEqual(meta['zoom'], 2)

    def test_video_and_static_export_one_full_width_file(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'input.mp4'
            subprocess.run([engine.ffmpeg_exe(), '-v', 'error', '-f', 'lavfi', '-i',
                            'testsrc2=size=160x90:rate=24:duration=0.5', '-c:v', 'libx264', str(source)], check=True)
            data, meta = engine.process_media(source, 'single', 5_000_000, fps=24, frame_height=700, zoom=2)
            self.check_output(data, (630, 700))
            self.assertEqual(meta['fps'], 24)
            self.assertEqual(meta['zoom'], 2)
            self.assertEqual(meta['resize_steps'], 0)
            self.assertEqual(meta['output_names'], ['single.gif'])
            still = Path(td) / 'input.png'
            Image.new('RGB', (80, 100), 'navy').save(still)
            data, _ = app.process_static_image(still, 'single', 5_000_000, frame_height=700, zoom=2)
            self.check_output(data, (630, 700))

    def test_http_default_engine_routes_single_gif_to_framed_worker(self):
        server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        app._configure_local_lifecycle(server, False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = io.BytesIO()
            Image.new('RGB', (80, 100), 'navy').save(payload, format='GIF')
            request = urllib.request.Request(
                f'http://127.0.0.1:{server.server_address[1]}/api/process?mode=single&filename=test.gif&limit=5000000&height=700&zoom=2',
                data=payload.getvalue(), headers={'Content-Type': 'image/gif'}, method='POST')
            with urllib.request.urlopen(request, timeout=30) as response:
                self.check_output(response.read(), (630, 700))
                self.assertIn('test_single.zip', response.headers['Content-Disposition'])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_pan_selects_source_edge_and_fit_keeps_whole_frame(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'edges.png'
            image = Image.new('RGB', (320, 90), 'red')
            ImageDraw.Draw(image).rectangle((160, 0, 319, 89), fill='blue')
            image.save(source)
            for pan, expected in [(-1, (255, 0, 0)), (1, (0, 0, 255))]:
                data, _ = app.process_static_image(source, 'single', frame_height=630, zoom=2, pan_x=pan)
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    with Image.open(io.BytesIO(z.read('single.png'))) as im:
                        self.assertEqual(im.size, (630, 630))
                        self.assertEqual(im.convert('RGB').getpixel((315, 315)), expected)
            data, _ = app.process_static_image(source, 'single', frame_height=630, fit='contain')
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                with Image.open(io.BytesIO(z.read('single.png'))) as im:
                    self.assertEqual(im.convert('RGB').getpixel((315, 0)), (0, 0, 0))
                    self.assertEqual(im.convert('RGB').getpixel((100, 315)), (255, 0, 0))
                    self.assertEqual(im.convert('RGB').getpixel((530, 315)), (0, 0, 255))


if __name__ == '__main__':
    unittest.main()
