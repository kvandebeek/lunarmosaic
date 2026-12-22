"""The three noise-reduction blocks (nr_wavelet, nr_nlm, nr_edge): they measure the noise arriving at them, lower it
on flat ground, keep a step edge, stay on the luminance chain, and render the same whole or in tiles."""
from pathlib import Path
import sys
import unittest

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[0]))
import block_catalog  # noqa: E402
import blocks as B  # noqa: E402
import chain  # noqa: E402

SIGMA = 0.01
STYLES = ('nr_wavelet', 'nr_nlm', 'nr_edge')


def noisy_disk(size=1024, seed=5):
    """A grey disk: 0.40 on the left half, 0.50 on the right (a vertical step through the centre), with white noise
    σ 0.01 on the disk only; the sky stays black."""
    y, x = np.mgrid[:size, :size].astype(np.float32)
    c = (size - 1) / 2
    disk = np.hypot(x - c, y - c) <= .43 * size
    clean = np.where(x < size // 2, .40, .50).astype(np.float32) * disk
    noise = np.random.default_rng(seed).standard_normal((size, size)).astype(np.float32) * SIGMA * disk
    grey = np.clip(clean + noise, 0, 1)
    return np.round(np.repeat(grey[..., None], 3, axis=2) * 65535).astype(np.uint16), clean


def doc_of(*entries):
    d = chain.empty()
    d['chains']['luminance'] = list(entries)
    return d


class NoiseReduction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.img, cls.clean = noisy_disk()
        cls.source = chain.ArraySource(cls.img)
        n = cls.img.shape[0]
        cls.flat_l = (slice(n // 2 - 150, n // 2 + 150), slice(n // 2 - 200, n // 2 - 40))
        cls.flat_r = (slice(n // 2 - 150, n // 2 + 150), slice(n // 2 + 40, n // 2 + 200))

    def run_block(self, type, params=None):
        e = chain.entry(type, params or {})
        doc = doc_of(e)
        stats = chain.prepare(self.source, doc)
        out = chain.render(self.source, stats, doc, 0, 0, self.source.h, self.source.w)
        return out, stats.blocks[e['id']]

    def test_noise_is_measured(self):
        _, st = self.run_block('nr_nlm')
        self.assertAlmostEqual(st['sigma'], SIGMA, delta=0.1 * SIGMA)
        _, st = self.run_block('nr_wavelet')
        self.assertEqual(len(st['noise']), 3)
        self.assertGreater(st['noise'][0], st['noise'][1])            # white noise: most of it in the finest layer

    def test_each_style_lowers_noise_and_keeps_the_step(self):
        n = self.img.shape[0]
        for type in STYLES:
            with self.subTest(block=type):
                out, _ = self.run_block(type)
                g = out[..., 1]
                self.assertTrue(np.allclose(out[..., 0], out[..., 2], atol=2 / 65535))   # grey stays grey
                left, right = g[self.flat_l], g[self.flat_r]
                residual = max(left.std(), right.std()) / SIGMA
                self.assertLess(residual, 0.5)
                rows = slice(n // 2 - 150, n // 2 + 150)
                # 4 px either side: wavelet soft-thresholding spreads the step over about 2 px, the others less
                step = g[rows, n // 2 + 3].mean() - g[rows, n // 2 - 4].mean()
                self.assertGreater(step, 0.095)                         # 0.10 in the clean image
                self.assertAlmostEqual(float(left.mean()), .40, delta=.003)
                self.assertAlmostEqual(float(right.mean()), .50, delta=.003)

    def test_zero_strength_changes_nothing(self):
        x = self.img.astype(np.float32) / 65535
        for type in STYLES:
            with self.subTest(block=type):
                out, _ = self.run_block(type, {'strength': 0})
                self.assertLess(float(np.abs(out - x).max()), 1e-6)

    def test_values_outside_the_range_pass_through(self):
        """A sharpening block's overshoot arrives above 1 or below 0: no style may clip it."""
        y = np.full((200, 200), .5, np.float32)
        y[:, :100] = 1.15
        y[:20] = -.05
        y += np.random.default_rng(3).standard_normal(y.shape).astype(np.float32) * .004
        x = np.dstack([y] * 3)
        ctx = type('Ctx', (), {'scale': 1.0})
        for type_ in STYLES:
            with self.subTest(block=type_):
                blk = B.BLOCKS[type_]
                p = blk.normalise({})
                out = blk.apply(x, p, blk.prepare('probe', x, p, ctx), ctx)[..., 0]
                self.assertAlmostEqual(float(out[40:, :90].mean()), 1.15, delta=.002)
                self.assertAlmostEqual(float(out[:15, 110:].mean()), -.05, delta=.002)

    def test_luminance_chain_only(self):
        for type in STYLES:
            with self.subTest(block=type):
                self.assertIsNone(block_catalog.refusal(type, 'luminance'))
                self.assertIsNotNone(block_catalog.refusal(type, 'colour'))
                self.assertIsNotNone(block_catalog.refusal(type, 'final'))
                d = chain.empty()
                d['chains']['final'] = [chain.entry(type)]
                self.assertTrue(chain.validate(d))

    def test_even_window_is_refused(self):
        with self.assertRaises(ValueError):
            chain.entry('nr_nlm', {'patch': 4})
        with self.assertRaises(ValueError):
            chain.entry('nr_nlm', {'patch': 9, 'search': 7})

    def test_tiles(self):
        """T-TILE: a region rendered in 256 px tiles equals the region rendered whole."""
        for type, params in (('nr_wavelet', {'layers': 5}), ('nr_nlm', {'search': 21}), ('nr_edge', {'radius': 4})):
            with self.subTest(block=type):
                doc = doc_of(chain.entry(type, params))
                stats = chain.prepare(self.source, doc)
                y0 = x0 = 112
                n = 800
                whole = chain.render(self.source, stats, doc, y0, x0, n, n)
                tiled = np.empty_like(whole)
                for ty in range(0, n, 256):
                    for tx in range(0, n, 256):
                        th, tw = min(256, n - ty), min(256, n - tx)
                        tiled[ty:ty + th, tx:tx + tw] = chain.render(self.source, stats, doc, y0 + ty, x0 + tx, th, tw)
                self.assertLessEqual(float(np.abs(tiled - whole).max()), 1e-5)


if __name__ == '__main__':
    unittest.main()
