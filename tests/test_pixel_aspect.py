import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
import media_engine as engine


class PixelAspectTests(unittest.TestCase):
    def test_probe_framing_and_crossfade_preserve_display_proportions(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            picture, video = folder / 'source.png', folder / 'source.mkv'
            im = Image.new('RGB', (320, 240), 'black')
            ImageDraw.Draw(im).rectangle((80, 80, 109, 139), fill='white')
            im.save(picture)
            subprocess.run([engine.ffmpeg_exe(), '-y', '-v', 'error', '-loop', '1', '-i', str(picture),
                '-vf', 'setsar=2', '-t', '1', '-r', '10', '-c:v', 'ffv1', '-pix_fmt', 'bgr0', str(video)], check=True)
            info = engine.probe_media(video)
            self.assertEqual((info['width'], info['height']), (640, 240))
            for fit in ('cover', 'contain', 'stretch'):
                filt = engine._source_filter(630, 300, 10, fit, 1, 0, 0, 'single')
                raw = subprocess.run([engine.ffmpeg_exe(), '-v', 'error', '-i', str(video), '-vf', filt,
                    '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], capture_output=True, check=True).stdout
                frame = Image.frombytes('RGB', (630, 300), raw)
                box = frame.getchannel('R').point(lambda v: 255 if v > 200 else 0).getbbox()
                width, height = box[2] - box[0], box[3] - box[1]
                if fit == 'stretch':
                    self.assertAlmostEqual(width / height, .7875, delta=.03)
                else:
                    self.assertAlmostEqual(width / height, 1, delta=.03)
            for blend in (0, .2):
                data, meta = engine.process_media(video, 'single', 5_000_000, fps=10, end=1, loop_blend=blend)
                self.assertEqual(meta['working_dimensions'], [630, 236])
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    raw = archive.read(archive.namelist()[0])
                self.assertLess(len(raw), 5_000_000)
                with Image.open(io.BytesIO(raw[:-1] + b';')) as gif:
                    box = gif.convert('RGB').getchannel('R').point(lambda v: 255 if v > 200 else 0).getbbox()
                    self.assertAlmostEqual((box[2] - box[0]) / (box[3] - box[1]), 1, delta=.03)


if __name__ == '__main__':
    unittest.main()
