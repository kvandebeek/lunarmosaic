"""Contract checks for the installed receiver and the immutable rendered project revision."""
import errno
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

import lrgb_workflow as workflow
import app
import atlas_view
import lrgb
import tifffile
import numpy as np


def respond(cli, *args):
    if not args:
        return dict(version='1.2.1', protocol=1, status='supported', max_side=32766, max_pixels=400000000)
    return dict(status='ready', version='1.2.1', request=args[-1])


class Handoff(unittest.TestCase):
    setUp = workflow.Workflow.setUp
    tearDown = workflow.Workflow.tearDown

    def build(self):
        self.app.build(['L'])
        return self.app.project.data['revision']

    def test_revision_and_stale_colour(self):
        rev = self.build()
        with self.assertRaisesRegex(ValueError, 'project changed'):
            self.app.open_in_lunaratlas(rev-1)
        self.app.project.stream('colour').update(mosaic='old.tif', state='failed')
        with self.assertRaisesRegex(ValueError, 'previous colour'):
            self.app.open_in_lunaratlas(rev)

    def test_older_receiver_does_not_render(self):
        rev = self.build()
        with patch.object(app, 'atlas_call', return_value=dict(status='supported', protocol=0)):
            with self.assertRaisesRegex(ValueError, 'Update LunarAtlas'):
                self.app.open_in_lunaratlas(rev)
        self.assertFalse((self.app.project.folder/'LunarAtlas').exists())

    def test_reopen_same_revision_and_new_copy(self):
        rev = self.build()
        p = self.app.project
        p.data['name'] = '🌕'
        with patch.object(app, 'atlas_call', side_effect=respond):
            out = Path(self.app.open_in_lunaratlas(rev)['path'])
            self.assertEqual(out.parent, p.folder / 'LunarAtlas')
            self.assertTrue(out.name.startswith('Moon-'))
            self.assertEqual(str(out), self.app.open_in_lunaratlas(rev)['path'])
            fresh = self.app.open_in_lunaratlas(rev, fresh=True)
            self.assertNotEqual(fresh['path'], str(out))
        normal = self.root/'normal.tif'
        self.app.get_scene().export(str(normal), p.chain_doc(), p.data['geometry'], p.layers)
        np.testing.assert_array_equal(tifffile.imread(out), tifffile.imread(normal))
        record = json.loads(Path(str(out)+'.handoff.json').read_text())
        self.assertEqual((record['revision'], record['sha256']), (rev, app.digest_file(out)))

    def test_retry_after_timeout_reuses_request_and_pixels(self):
        rev = self.build()
        sent = []

        def timeout(cli, *args):
            if args:
                sent.append(args)
                if len(sent) == 1:
                    raise ValueError('timeout')
            return respond(cli, *args)

        with patch.object(app, 'atlas_call', side_effect=timeout):
            with self.assertRaisesRegex(ValueError, 'TIFF saved'):
                self.app.open_in_lunaratlas(rev)
            self.app.open_in_lunaratlas(rev)
        self.assertEqual(len(sent), 2)
        self.assertEqual(*sent)

    def test_no_links_and_a_racing_file(self):
        rev = self.build()

        def occupied(src, dest):
            Path(dest).write_bytes(b'other writer')
            raise OSError(errno.EPERM, 'no links')

        with patch.object(app, 'atlas_call', side_effect=respond), patch.object(lrgb.os, 'link', occupied):
            with self.assertRaisesRegex(ValueError, 'unique name'):
                self.app.open_in_lunaratlas(rev)
        files = list((self.app.project.folder/'LunarAtlas').glob('*.tif'))
        self.assertEqual(len(files), 5)
        self.assertTrue(all(f.read_bytes() == b'other writer' for f in files))

    def test_midnight_and_mixed_captures(self):
        names = ['2026-09-20-2359_0-Moon.tif', '2026-09-21-0001_0-Moon.tif']
        self.assertEqual(app.atlas_times(names)['capture_utc'], '2026-09-21T00:00:00Z')
        self.assertIsNone(app.atlas_times(names + ['untimed.tif'])['capture_utc'])
        self.assertIsNone(app.atlas_times(names + ['2026-09-22-0001_0-Moon.tif'])['capture_utc'])

    def test_vendored_viewer_never_downgrades_cards(self):
        sidecar = Path(atlas_view.sidecar_path(str(self.lp)))
        sidecar.write_text(json.dumps(dict(edits=dict(schema='lunaratlas.edits/2', knowledge_cards=[{}]))))
        before = sidecar.read_bytes()
        with self.assertRaisesRegex(ValueError, 'current LunarAtlas'):
            atlas_view.write_edits(str(self.lp), dict(hidden=['Tycho']), threading.Lock(), 1)
        self.assertEqual(sidecar.read_bytes(), before)


    def test_export_options_and_same_dimensions_do_not_mix_handoffs(self):
        self.app.inputs('L', [str(self.lp)], {'pixel_um': 2.9, 'focal_mm': 2000})
        self.assertEqual(self.app.build(['L', 'RGB']), {'L': 'built', 'RGB': 'built'})
        p = self.app.project
        rev = p.data['revision']
        options = dict(factor=.5, layer='luminance', padding={'left': 12})
        with patch.object(app, 'atlas_call', side_effect=respond):
            sent = Path(self.app.open_in_lunaratlas(rev, options=options)['path'])
            again = self.app.open_in_lunaratlas(rev, options=options)['path']
            different = self.app.open_in_lunaratlas(rev, options=dict(options, layer='composite'))['path']
        self.assertEqual(again, str(sent))
        self.assertNotEqual(different, str(sent))
        expected = self.root/'luminance-half.tif'
        rendered = self.app.get_scene().export(str(expected), p.chain_doc(), p.data['geometry'], p.layers,
                                               factor=.5, layer='luminance', padding={'left': 12})
        np.testing.assert_array_equal(tifffile.imread(sent), tifffile.imread(expected))
        record = json.loads(Path(str(sent)+'.handoff.json').read_text())
        self.assertEqual((record['width'], record['height']), (rendered['width'], rendered['height']))
        self.assertEqual(record['export']['padding']['left'], 12)
        self.assertAlmostEqual(record['arcsec_per_pixel'], 2 * p.stream('luminance')['canvas_arcsec_px'])

if __name__ == '__main__':
    unittest.main()
