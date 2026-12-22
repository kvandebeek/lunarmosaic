"""Templates and the default project folder (templates.py).

T-TPL-STORE   a template is saved without what belongs to one image, listed, loaded, replaced only when asked, deleted
T-TPL-FIT     fitting multiplies pixel sizes on every path and moves wavelet layers at a different scale
T-TPL-APP     a project created with a template gets its blocks; the fit waits for the luminance build's pixel scale
T-TPL-HOME    the default project folder is kept in the settings and must exist
T-TPL-ROUTES  the interface's routes: settings, a project created with a template, save, apply (revision-checked),
              the undo that restores where the chain came from, delete
"""
import copy
import json
import urllib.error
import urllib.request
from pathlib import Path
import sys
import tempfile
import unittest
import numpy as np
import tifffile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import chain
import templates
from app import Application, start_server


def sample():
    doc = chain.empty()
    doc['chains']['luminance'] = [
        chain.entry('wavelets', dict(biases=[0.2, 0.1, 0.05, 0.0], denoise=[1.0, 0.5])),
        chain.entry('unsharp_mask', dict(amount=80, radius=1.5), limb_fade_px=10),
        chain.entry('deconvolution', dict(dering_radius=3.0)),
        chain.entry('contrast', dict(strength=0.2))]
    doc['chains']['colour'] = [chain.entry('gaussian_blur', dict(sigma=2.0), limb_fade_px=40),
                               chain.entry('white_balance', dict(white={'mode': 'rect', 'rect': [1, 2, 30, 40]}))]
    doc['chains']['final'] = [chain.entry('saturation', dict(factor=1.5, chroma_blur_px=4)),
                              chain.entry('gaussian_blur', dict(sigma=1.0))]
    doc['previews'] = [dict(id='p1', rect=[0, 0, 10, 10])]
    return doc


class Templates(unittest.TestCase):
    def test_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = templates.Store(tmp)
            self.assertEqual(store.list(), [])
            store.save('My finish', sample(), 0.21)
            with self.assertRaises(ValueError):
                store.save('My finish', sample(), 0.21)
            store.save('My finish', sample(), 0.105, overwrite=True)
            (Path(tmp)/'templates'/'broken.json').write_text('{')
            self.assertEqual([(t['name'], t['arcsec_px'], t['blocks']) for t in store.list()],
                             [('My finish', 0.105, dict(luminance=4, colour=2, final=2))])
            t = store.load('My finish')
            self.assertEqual(t['chain']['previews'], [])
            self.assertEqual(t['chain']['chains']['colour'][1]['params']['white'], {'mode': 'auto'})
            for bad in ('', '  ', '../x', 'a/b', '.hidden', 'x' * 61, None):
                with self.assertRaises(ValueError):
                    store.save(bad, sample())
            store.delete('My finish')
            self.assertEqual(store.list(), [])
            with self.assertRaises(ValueError):
                store.load('My finish')

    def test_fit(self):
        doc = chain.normalised(sample())
        same, notes = templates.fit(doc, 0.21, 0.212)
        self.assertEqual((same, notes), (doc, []))
        out, notes = templates.fit(doc, 0.21, 0.105)        # twice as many pixels across every lunar detail
        lum = out['chains']['luminance']
        self.assertEqual(lum[0]['params']['biases'], [0.0, 0.2, 0.1, 0.05, 0.0])
        self.assertEqual(lum[0]['params']['denoise'], [0.0, 1.0, 0.5, 0.0, 0.0])
        self.assertEqual((lum[1]['params']['radius'], lum[1]['params']['amount'], lum[1]['limb_fade_px']), (3.0, 80.0, 20.0))
        self.assertEqual((lum[2]['params']['dering_radius'], lum[2]['params']['psf']['airy_radius']), (6.0, 6.0))
        self.assertEqual(lum[3], doc['chains']['luminance'][3])
        colour = out['chains']['colour']
        self.assertEqual((colour[0]['params']['sigma'], colour[0]['limb_fade_px']), (4.0, 80.0))
        self.assertEqual(colour[1], doc['chains']['colour'][1])
        sat = out['chains']['final'][0]['params']
        self.assertEqual((sat['factor'], sat['chroma_blur_px']), (1.5, 8.0))
        self.assertEqual(out['chains']['final'][1]['params']['sigma'], 2.0)
        self.assertEqual(notes, [])
        back, _ = templates.fit(out, 0.105, 0.21)
        self.assertEqual(back['chains']['luminance'][0]['params']['biases'][:4], [0.2, 0.1, 0.05, 0.0])
        self.assertEqual(back['chains']['luminance'][1]['params']['radius'], 1.5)
        part, _ = templates.fit(doc, 0.21, 0.21 / 2 ** .5)   # half a layer: each bias is shared between two layers
        self.assertEqual(part['chains']['luminance'][0]['params']['biases'], [0.1, 0.15, 0.075, 0.025, 0.0])
        far, notes = templates.fit(doc, 0.21, 0.21 / 64)
        self.assertEqual(len(far['chains']['luminance'][0]['params']['biases']), 8)
        self.assertTrue(any('coarsest' in n for n in notes))
        self.assertEqual(far['chains']['final'][0]['params']['chroma_blur_px'], 20.0)
        self.assertEqual(chain.validate(far), [])
        coarse, notes = templates.fit(doc, 0.21, 0.84)
        self.assertEqual(coarse['chains']['luminance'][0]['params']['biases'], [0.05, 0.0, 0.0, 0.0])
        self.assertTrue(any('finest' in n for n in notes))
        self.assertEqual(chain.validate(coarse), [])

    def test_fit_leaves_noise_reduction_sizes(self):
        """Noise is per pixel at any scale: the noise-reduction blocks keep their sizes, and nothing is noted."""
        doc = chain.empty()
        doc['chains']['luminance'] = [chain.entry('nr_wavelet', dict(layers=4)),
                                      chain.entry('nr_nlm', dict(patch=7, search=21)),
                                      chain.entry('nr_edge', dict(radius=3))]
        doc = chain.normalised(doc)
        for to in (0.105, 0.84):
            self.assertEqual(templates.fit(doc, 0.21, to), (doc, []))

    def test_application(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = Application(home=root/'home')
            try:
                app.select(root/'one', create=True, name='One')
                app.project.set_chain(sample())
                app.project.save()
                self.assertEqual(app.save_template('Finish'), 'Finish')       # no optics: saved without a scale
                self.assertIsNone(app.settings()['templates'][0]['arcsec_px'])
                app.store.save('Finish', sample(), 0.21, overwrite=True)
                with self.assertRaises(ValueError):
                    app.select(root/'none', create=True, name='None', template='Missing')
                self.assertFalse((root/'none').exists())
                app.select(root/'two', create=True, name='Two', template='Finish')
                p = app.project
                self.assertEqual([e['type'] for e in p.chain_doc()['chains']['luminance']],
                                 ['wavelets', 'unsharp_mask', 'deconvolution', 'contrast'])
                self.assertEqual(p.data['template']['pending'], True)
                ids = {e['id'] for k in chain.PATHS for e in p.chain_doc()['chains'][k]}
                self.assertFalse(ids & {e['id'] for k in chain.PATHS for e in sample()['chains'][k]})
                raw = root/'panel.tif'
                tifffile.imwrite(raw, np.full((96, 96), 4096, dtype=np.uint16))
                app.inputs('L', [str(raw)], dict(pixel_um=1, focal_mm=1964.4285714285713))
                app.apply_template(app.store.load('Finish'))
                self.assertTrue(p.data['template']['pending'])                 # even with optics, wait for the build
                self.assertEqual(p.chain_doc()['chains']['luminance'][1]['params']['radius'], 1.5)
                self.assertEqual(app.build(['L'], {'canvas_scale': .5}), {'L': 'built'})
                self.assertEqual(p.data['template']['pending'], False)
                self.assertEqual(p.data['template']['fitted_to'], 0.105)
                self.assertEqual(p.chain_doc()['chains']['luminance'][1]['params']['radius'], 3.0)
                app.fit_pending_template(p)                                   # once only
                self.assertEqual(p.chain_doc()['chains']['luminance'][1]['params']['radius'], 3.0)
                app.apply_template(app.store.load('Finish'), fit=False)
                self.assertEqual(p.chain_doc()['chains']['luminance'][1]['params']['radius'], 1.5)
                app.apply_template(app.store.load('Finish'))
                self.assertEqual(p.chain_doc()['chains']['luminance'][1]['params']['radius'], 3.0)
                self.assertEqual(app.save_template('Fine'), 'Fine')
                self.assertEqual(app.store.load('Fine')['arcsec_px'], 0.105)
                app.import_chain(copy.deepcopy(sample()))
                self.assertNotIn('template', p.data)
                p.save()
                self.assertEqual(type(p).open(p.folder).chain_doc(), p.chain_doc())
                app.select(root/'no-optics', create=True)
                app.inputs('L', [str(raw)])
                app.build(['L'])
                app.apply_template(app.store.load('Finish'))
                self.assertFalse(app.project.data['template']['pending'])
                app.project.unbuild('luminance')
                app.project.data['template'] = {'pending': True, 'arcsec_px': 'x'}  # an old malformed record
                app.inputs('L', [str(raw)], dict(pixel_um=1, focal_mm=1800))
                self.assertEqual(app.build(['L']), {'L': 'built'})
                self.assertFalse(app.project.data['template']['pending'])
                restored = type(p).open(app.project.folder)
                self.assertNotIn('template', restored.data)
                self.assertEqual(restored.chain_doc(), app.project.chain_doc())
            finally:
                app.close()
            bare = Application()
            try:
                self.assertEqual(bare.settings()['enabled'], False)
                with self.assertRaises(ValueError):
                    bare.select(root/'three', create=True, template='Finish')
            finally:
                bare.close()

    def test_default_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = templates.Store(Path(tmp)/'home')
            self.assertIsNone(store.projects_folder())
            for bad in ('relative/folder', str(Path(tmp)/'missing')):
                with self.assertRaises(ValueError):
                    store.set_projects_folder(bad)
            store.set_projects_folder(tmp)
            self.assertEqual(store.projects_folder(), tmp)
            store.set_projects_folder(None)
            self.assertIsNone(store.projects_folder())

    def test_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = Application(home=root/'home')
            srv = start_server(0, app=app, token='template-token', log=lambda *a, **k: None)
            import threading
            threading.Thread(target=srv.serve_forever, daemon=True).start()

            def call(path, data=None, status=200):
                req = urllib.request.Request(srv.url()+'/api/'+path, data=None if data is None else json.dumps(data).encode(),
                                             headers={'X-LA-Token': 'template-token', 'Content-Type': 'application/json'})
                try:
                    with urllib.request.urlopen(req) as r:
                        code, body = r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    code, body = e.code, json.loads(e.read())
                    e.close()
                self.assertEqual(code, status, body)
                return body
            try:
                (root/'projects').mkdir()
                self.assertEqual(call('settings')['projects_folder'], None)
                call('settings', dict(projects_folder=str(root/'projects')))
                call('settings', dict(projects_folder=str(root/'missing')), 400)
                s = call('settings')
                self.assertEqual((s['projects_folder'], s['projects_folder_available'], s['templates']),
                                 (str(root/'projects'), True, []))
                app.store.save('Finish', sample(), 0.21)
                call('new', dict(folder=str(root/'projects'/'A.lunarmosaic'), name='', template='Nope'), 400)
                p = call('new', dict(folder=str(root/'projects'/'A.lunarmosaic'), name='', template='Finish'))['project']
                self.assertEqual((p['name'], p['template']['name'], p['template']['pending']), ('Untitled Moon', 'Finish', True))
                self.assertEqual(len(p['chain']['chains']['luminance']), 4)
                call('template-save', dict(id=p['id'], name='Finish'), 400)                       # exists
                call('template-save', dict(id=p['id'], name='Copy'))
                self.assertEqual([t['name'] for t in call('settings')['templates']], ['Copy', 'Finish'])
                call('template-apply', dict(id=p['id'], revision=p['revision'] - 1, name='Copy'), 409)
                q = call('template-apply', dict(id=p['id'], revision=p['revision'], name='Copy', fit=False))['project']
                self.assertEqual((q['template']['name'], q['template']['pending']), ('Copy', False))
                doc = dict(format=chain.FORMAT, version=chain.VERSION, **p['chain'])
                back = call('chain', dict(id=p['id'], revision=q['revision'], chain=doc, template=p['template']))['project']
                self.assertEqual((back['template'], back['chain']['chains']), (p['template'], p['chain']['chains']))
                edited = copy.deepcopy(doc)
                edited['chains']['luminance'][1]['params']['radius'] = 2.5
                for bad in (dict(p['template'], arcsec_px='x'), dict(p['template'], pending=1), {}, []):
                    call('chain', dict(id=p['id'], revision=back['revision'], chain=edited, template=bad), 400)
                self.assertEqual(call('state')['project'], back)
                saved = call('chain', dict(id=p['id'], revision=back['revision'], chain=edited))['project']
                self.assertFalse(saved['template']['pending'])
                gone = call('chain', dict(id=p['id'], revision=saved['revision'], chain=doc, template=None))['project']
                self.assertNotIn('template', gone)
                call('template-delete', dict(name='Copy'))
                call('template-delete', dict(name='../x'), 400)
                self.assertEqual([t['name'] for t in call('settings')['templates']], ['Finish'])
            finally:
                srv.shutdown()
                srv.server_close()
                app.close()


if __name__ == '__main__':
    unittest.main()
