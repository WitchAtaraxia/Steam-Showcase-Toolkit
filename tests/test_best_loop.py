import sys
import unittest
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / "runtime"
sys.path.insert(0, str(RUNTIME))

import media_engine


class BestLoopTests(unittest.TestCase):
    def test_refinement_uses_color_not_only_luma(self):
        size = 8
        plane = size * size

        def frame(u, v):
            return bytes([100] * plane + [u] * plane + [v] * plane)

        frames = [frame(128, 128) for _ in range(30)]
        # Candidate A looks identical in grayscale but crosses a large chroma change.
        for i in range(3, 8):
            frames[i] = frame(70, 190)
        for i in range(13, 18):
            frames[i] = frame(190, 70)
        # Candidate B has matching color on both sides of the proposed seam.
        for i in list(range(8, 13)) + list(range(18, 23)):
            frames[i] = frame(90, 165)

        candidates = [
            {"start": 0.5, "end": 1.5, "difference": 0.0},
            {"start": 1.0, "end": 2.0, "difference": 0.0},
        ]
        refined = media_engine._refine_loop_candidates_from_frames(
            frames, 0.0, 3.0, 10.0, size, candidates
        )
        self.assertAlmostEqual(refined[0]["start"], 1.0, delta=0.21)
        self.assertAlmostEqual(refined[0]["end"], 2.0, delta=0.21)


if __name__ == "__main__":
    unittest.main()
