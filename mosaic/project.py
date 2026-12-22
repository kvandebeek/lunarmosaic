"""Durable, versioned LRGB project (schema 4); source images are never edited.

Schema 4 (plan §4.6): a list of panel sets, each feeding a stream — any number of luminance sets, built jointly
into one luminance mosaic on the finest set's grid (phase 5), and the colour: one RGB set, or three mono filter sets
(R, G, B), each placed panel by panel onto the luminance and combined into one colour image; the build state of each stream;
geometry (rotation, mirror, coverage, an optional crop) and view (layer visibility) kept apart from the editing chain, which the
interface edits block by block (phase 7). A schema-3 project's flat adjustments become its first chain.

Projects of schema 1–3 are migrated once, on opening, and the original file is kept as project.v<N>.json.
"""
from pathlib import Path
import copy
import hashlib
import json
import math
import os
import shutil
import tempfile
import uuid
from datetime import datetime, timezone

import chain
import templates

SCHEMA = 4
STREAMS = ('luminance', 'colour')
GEOMETRY_KEYS, VIEW_KEYS = ('rotation', 'mirror', 'coverage'), ('l_visible', 'rgb_visible')
DEFAULT_EDITS = dict(saturation=1.0, smoothing=0.0, strength=1.0,
                     highlights=0.0, contrast=0.0, rotation=0.0, coverage='full', mirror=False,
                     wavelets=[0.0, 0.0, 0.0, 0.0], wavelet_kernel='linear', wavelet_denoise=2.0,
                     usm_amount=0.0, usm_radius=1.0, usm_threshold=.01,
                     l_visible=True, rgb_visible=True)
RANGES = dict(saturation=(0, 4), smoothing=(0, 8), strength=(0, 1),
              highlights=(0, 1), contrast=(-1, 1), rotation=(-180, 180), wavelet_denoise=(0, 5),
              usm_amount=(0, 1), usm_radius=(.3, 5), usm_threshold=(0, .05))
# what a set holds; everything else a schema-3 set held is its stream's build state
SET_KEYS = ('id', 'stream', 'label', 'inputs', 'optics', 'skipped', 'headers', 'scale_estimate', 'filter')
FILTERS = ('R', 'G', 'B')     # mono filter sets of the colour stream: their ids are the filter names
FILTER_LABELS = dict(R='Red filter', G='Green filter', B='Blue filter')
OPTICS = ('pixel_um', 'focal_mm', 'barlow', 'aperture_mm', 'wavelength_nm')
BUILD_STATES = ('empty', 'ready', 'queued', 'building', 'built', 'failed', 'interrupted', 'missing')
CANVAS_CAP_MPX = 400          # above this the canvas needs confirming (plan phase 5)


def now():
    return datetime.now(timezone.utc).isoformat()


def new_set(key, stream, label):
    return dict(id=key, stream=stream, label=label, inputs=[], optics={})


def new_filter_set(f):
    return dict(new_set(f, 'colour', FILTER_LABELS[f]), filter=f)


def new_stream():
    return dict(state='empty', mosaic=None, error=None)


def split_set(old):
    """A schema-3 set (or a phase-4 schema-4 one) -> (its set fields, its build state)."""
    return ({k: copy.deepcopy(v) for k, v in old.items() if k in SET_KEYS},
            {k: copy.deepcopy(v) for k, v in old.items() if k not in SET_KEYS})


def clean_optics(optics):
    """Optics as entered: positive numbers (µm, mm, ×, mm, nm), blanks dropped; raises ValueError."""
    if not isinstance(optics, dict) or set(optics) - set(OPTICS):
        raise ValueError('Optics are ' + ', '.join(OPTICS) + '.')
    clean = {}
    for name in OPTICS:
        v = optics.get(name)
        if v in (None, ''):
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise ValueError('Optics values must be positive numbers.') from None
        if not math.isfinite(v) or not 0 < v < 100000:
            raise ValueError('Optics values must be positive numbers.')
        clean[name] = v
    return clean


def arcsec_px(optics):
    """The pixel scale from optics, 206.265 × pixel µm ÷ (focal mm × Barlow), or None without them."""
    if optics.get('pixel_um') and optics.get('focal_mm'):
        return 206.265 * optics['pixel_um'] / (optics['focal_mm'] * optics.get('barlow', 1.0))
    return None


def luminance_scales(sets):
    """{set id: {rel, arcsec_px, source}} for the luminance sets with panels: rel = the set's pixel scale ÷ the
    finest set's (≥ 1). From optics; otherwise from a confirmed estimate against another set (D10). One set needs
    neither. Raises ValueError naming a set whose scale is unknown or unconfirmed: a mixed stream is never built on
    a guess."""
    sets = [s for s in sets if s['stream'] in ('luminance', 'both') and s.get('inputs')]
    if len(sets) == 1:
        a = arcsec_px(sets[0].get('optics', {}))
        return {sets[0]['id']: dict(rel=1.0, arcsec_px=a, source='optics' if a else 'single set')}
    known = {s['id']: (arcsec_px(s.get('optics', {})), 'optics') for s in sets if arcsec_px(s.get('optics', {}))}
    ratios = {}
    for s in sets:
        e = s.get('scale_estimate')
        if s['id'] not in known and e:
            if not e.get('confirmed'):
                raise ValueError(f'Confirm the estimated scale of set {s.get("label") or s["id"]} '
                                 f'({e["ratio"]:.3f}× {e["relative_to"]}) before building.')
            ratios[s['id']] = (e['relative_to'], e['ratio'])
    # resolve estimates against sets of known scale; with no optics at all, against an arbitrary unit
    scale = {k: v[0] for k, v in known.items()}
    source = {k: v[1] for k, v in known.items()}
    unit = None
    for _ in range(len(sets)):
        for sid, (ref, r) in ratios.items():
            if sid not in scale and ref in scale:
                scale[sid], source[sid] = r * scale[ref], 'estimated'
        if not known and unit is None and ratios:
            unit = next(iter(ratios.values()))[0]
            scale.setdefault(unit, 1.0)
            source.setdefault(unit, 'estimated')
    missing = [s for s in sets if s['id'] not in scale]
    if missing:
        s = missing[0]
        raise ValueError(f'Set {s.get("label") or s["id"]} needs its optics (pixel size and focal length) or an '
                         'estimated scale before a mixed build.')
    finest = min(scale.values())
    absolute = bool(known)
    return {sid: dict(rel=scale[sid] / finest, arcsec_px=scale[sid] if absolute else None, source=source[sid])
            for sid in scale}


def _entry(path, type, params):
    """A block whose id follows from where it sits: the same adjustments always give the same chain document, so
    the statistics cached for it stay valid (random ids would make every slider move look like a new chain)."""
    e = chain.entry(type, params)
    e['id'] = hashlib.sha1(f'{path}/{type}'.encode()).hexdigest()[:8]
    return e


def edits_to_chain(edits):
    """The schema-3 adjustments as a chain (plan Appendix D), and the notes on what changed in meaning.

    Two departures from Appendix D, both because the current interface keeps editing these sliders through this
    translation until phase 7 (DESIGN.md §9): highlights and contrast join the luminance chain, where the old
    renderer applied them (before the merge, so the luminance view still shows them); and their strength follows
    the slider (0.49 × value; the old contrast had midtone slope 1 + value/2, the block 1 + strength) instead of
    being switched on at the block's default — negative contrast included, which the block accepts."""
    doc, notes = chain.empty(), []
    lum, col = doc['chains']['luminance'], doc['chains']['colour']
    if any(edits['wavelets']):
        # the same layer gains (1 + amount = 1 + 10 × bias); they now act on stored values, as in PixInsight
        lum.append(_entry('luminance', 'wavelets', {'biases': [a / 10 for a in edits['wavelets']],
                                                    'kernel': edits['wavelet_kernel'], 'denoise': [edits['wavelet_denoise']] * 4}))
        notes.append('Wavelet sharpening now works on the stored values, as PixInsight does, with the same layer gains.')
    if edits['usm_amount'] > 0:
        lum.append(_entry('luminance', 'unsharp_mask', {'amount': edits['usm_amount'] * 100, 'radius': edits['usm_radius'],
                                                        'threshold': edits['usm_threshold'] * 255, 'mode': 'luminosity'}))
        notes.append('The unsharp mask now behaves as Photoshop\'s: its threshold is soft and its radius slightly wider.')
    if edits['highlights'] > 0:
        lum.append(_entry('luminance', 'highlights', {'strength': 0.49 * edits['highlights']}))
    if edits['contrast'] != 0:
        lum.append(_entry('luminance', 'contrast', {'strength': 0.49 * edits['contrast']}))
    if edits['highlights'] > 0 or edits['contrast'] != 0:
        notes.append('Highlights and contrast now use the finishing tool\'s curves; check their strength.')
    if edits['smoothing'] > 0:
        col.append(_entry('colour', 'gaussian_blur', {'sigma': edits['smoothing']}))
        notes.append('Colour smoothing now blurs the colour image, whose lightness the merge does not use.')
    if edits['saturation'] != 1:
        col.append(_entry('colour', 'saturation', {'factor': max(edits['saturation'], 0.01), 'passes': 1, 'lunar_hue': False}))
    doc['chains']['merge']['strength'] = float(edits['strength'])
    return doc, notes


def chain_part(doc):
    """The chain document as a project stores it (without format and version)."""
    return {k: copy.deepcopy(doc[k]) for k in ('protect_space', 'chains', 'previews')}


def chain_doc(part):
    return dict(format=chain.FORMAT, version=chain.VERSION, **copy.deepcopy(part))


def migrate(data):
    """Schema 1–3 -> 4, without changing the values of what carries over; returns (data, notes)."""
    edits = dict(copy.deepcopy(DEFAULT_EDITS), **data.get('edits', {}))
    sets, streams = [], {}
    for key, stream, label in (('L', 'luminance', 'Luminance'), ('RGB', 'colour', 'Colour')):
        part, state = split_set(data['sets'][key])
        sets.append(dict(new_set(key, stream, label), **part, id=key, stream=stream))
        streams[stream] = dict(new_stream(), **state)
    streams['colour']['legacy_match'] = data.get('match')
    Project.validate_edits(edits)
    doc, notes = edits_to_chain(edits)
    out = dict(version=SCHEMA, id=data['id'], name=data.get('name', 'Untitled Moon'), created=data.get('created', now()),
               updated=data.get('updated', now()), revision=data.get('revision', 0), sets=sets, **streams,
               orientation=data.get('orientation'),
               geometry={k: edits[k] for k in GEOMETRY_KEYS}, view={k: edits[k] for k in VIEW_KEYS},
               chain=chain_part(doc), notes=notes)
    return out, notes


def from_phase4(data):
    """Earlier schema-4 layouts (phases 4–6, never released): build state in each set moves to the streams, and the
    flat adjustments the interface edited until phase 7 are dropped — the chain already holds them."""
    if 'legacy_edits' in data:
        data = copy.deepcopy(data)
        del data['legacy_edits']
    if 'luminance' in data or not any('state' in s for s in data.get('sets', [])):
        return data
    data = copy.deepcopy(data)
    for s in list(data['sets']):
        part, state = split_set(s)
        data['sets'][data['sets'].index(s)] = part
        if s.get('stream') in STREAMS:
            data[s['stream']] = dict(new_stream(), **data.get(s['stream'], {}), **state)
    return data


class Project:
    def __init__(self, folder, data):
        self.folder = Path(folder).expanduser().resolve()
        self.data = data

    @classmethod
    def create(cls, folder, name='Untitled Moon'):
        folder = Path(folder).expanduser().resolve()
        if folder.exists() and any(p.name not in ('project.json.lock', 'derived') for p in folder.iterdir()):
            raise ValueError('Choose a new or empty project folder.')
        folder.mkdir(parents=True, exist_ok=True)
        edits = copy.deepcopy(DEFAULT_EDITS)
        p = cls(folder, dict(version=SCHEMA, id=uuid.uuid4().hex, name=str(name)[:120], created=now(), updated=now(),
                             revision=0, sets=[new_set('L', 'luminance', 'Luminance'), new_set('RGB', 'colour', 'Colour')],
                             luminance=new_stream(), colour=dict(new_stream(), legacy_match=None), orientation=None,
                             geometry={k: edits[k] for k in GEOMETRY_KEYS}, view={k: edits[k] for k in VIEW_KEYS},
                             chain=chain_part(chain.empty()), notes=[]))
        (folder / 'derived').mkdir(exist_ok=True)
        p.save()
        return p

    @classmethod
    def open(cls, folder):
        """Open a project, migrating schema 1–3 in memory; it is saved only when opening changed something (a
        migration, an interrupted build, a missing mosaic), so opening twice leaves the revision alone."""
        folder = Path(folder).expanduser().resolve()
        if folder.name == 'project.json':
            folder = folder.parent
        path = folder / 'project.json'
        data = json.loads(path.read_text('utf-8'))
        version = data.get('version')
        if version in (1, 2, 3):
            if not isinstance(data.get('sets'), dict) or set(data['sets']) != {'L', 'RGB'}:
                raise ValueError('The project has invalid panel sets.')
            backup = folder / f'project.v{version}.json'
            if not backup.exists():                       # migration is one-way: keep the original
                shutil.copy2(path, backup)
            data, _ = migrate(data)
        elif version != SCHEMA:
            raise ValueError('This project version is not supported.')
        before = copy.deepcopy(data)
        data = from_phase4(data)
        p = cls(folder, data)
        p.validate()
        lum, colour = data['luminance'], data['colour']
        if 'template' in data:
            try:
                template = templates.validate_origin(data['template'])
            except ValueError:
                template = None
            if template is None:
                del data['template']
            else:
                template['pending'] = template['pending'] and not lum.get('mosaic')
                data['template'] = template
        derived = folder / 'derived'
        if derived.is_dir():
            current = {data[n].get('mosaic') for n in STREAMS} | {data['colour'].get('report')}
            generations = sorted(derived.glob('colour_canvas.*.tif'), key=lambda x: x.stat().st_mtime, reverse=True)
            for old in generations[2:]:
                report = old.with_name(old.name.replace('colour_canvas.', 'colour_place.').replace('.tif', '.json'))
                if str(old.relative_to(folder)) not in current:
                    old.unlink(missing_ok=True); report.unlink(missing_ok=True)
            for pattern in ('.north-*', '.north-job-*'):
                for stale in derived.glob(pattern):
                    if stale.is_dir():
                        shutil.rmtree(stale, ignore_errors=True)
        for name in STREAMS:
            st = data[name]
            if st['state'] in ('building', 'queued'):
                st.update(state='interrupted', error='Build interrupted. Restart this set; completed mosaics were kept.')
            if st.get('mosaic') and not p.path(st['mosaic']).is_file():
                p.forget(name)
                st.update(state='missing', error='The built mosaic is missing.')
        if not lum.get('mosaic') and colour.get('mosaic') and (colour.get('report') or p.set('RGB')['stream'] == 'both'):
            p.forget('colour')                  # older unbuilds left a placed colour canvas behind
        if version != SCHEMA or data != before:
            p.save()
        return p

    def forget(self, name):
        """Drop a build and its dependent results. Source sets and derived files stay on disk."""
        for stream in STREAMS if name == 'luminance' else (name,):
            st = self.data[stream]
            st.clear()
            st.update(new_stream())
            self.refresh_state(stream)
        self.data['geometry']['coverage'] = 'full'
        if name == 'luminance':
            self.data['geometry'].pop('crop', None)      # it was an area of the luminance canvas
        self.data['view']['l_visible'] = True

    def unbuild(self, name):
        """Make a built stream's sets editable again (its panels and optics), by forgetting its mosaic."""
        if name not in STREAMS:
            raise ValueError('Choose luminance or colour.')
        if not self.data[name].get('mosaic'):
            raise ValueError('This mosaic is not built.')
        self.forget(name)

    def validate(self):
        """Sets, geometry, view and chain (plan phase 4); raises ValueError with the first problem."""
        d = self.data
        sets = d.get('sets')
        ids = [s.get('id') if isinstance(s, dict) else None for s in sets] if isinstance(sets, list) else []
        if (not ids or len(set(ids)) != len(ids) or 'L' not in ids or 'RGB' not in ids
                or any(not isinstance(i, str) or not i or len(i) > 32 for i in ids)
                or any(s.get('stream') not in STREAMS + ('both',) or not isinstance(s.get('inputs'), list)
                       or not isinstance(s.get('optics', {}), dict) for s in sets)
                or self.set('L')['stream'] != 'luminance' or self.set('RGB')['stream'] not in ('colour', 'both')
                or any(s.get('filter') is not None and (s['id'] != s['filter'] or s['stream'] != 'colour') for s in sets)
                or any(s['stream'] in ('colour', 'both') and s['id'] != 'RGB' and s.get('filter') not in FILTERS
                       for s in sets)):
            raise ValueError('The project has invalid panel sets.')
        if self.set('RGB')['stream'] == 'both' and any(s['inputs'] for s in self.sets_of('luminance')):
            raise ValueError('A colour set that feeds both streams is the only data: the luminance sets must be empty.')
        if self.filters() and set(self.filters()) != set(FILTERS):
            raise ValueError('Filter colour needs all three sets: R, G and B.')
        if self.filters() and (self.set('RGB')['inputs'] or self.set('RGB')['stream'] == 'both'):
            raise ValueError('Colour comes from the RGB set or from the R, G and B filter sets, not both.')
        for name in STREAMS:
            if not isinstance(d.get(name), dict) or d[name].get('state') not in BUILD_STATES:
                raise ValueError(f'The project\'s {name} build state is invalid.')
        for key, keys, optional in (('geometry', GEOMETRY_KEYS, {'crop'}), ('view', VIEW_KEYS, set())):
            if not isinstance(d.get(key), dict) or not set(keys) <= set(d[key]) <= set(keys) | optional:
                raise ValueError(f'The project\'s {key} is invalid.')
        self.validate_geometry(d['geometry'])
        self.validate_view(d['view'])
        problems = chain.validate(self.chain_doc()) if isinstance(d.get('chain'), dict) else [(None, 'It has none.')]
        if problems:
            raise ValueError('The project\'s chain is invalid: ' + ' '.join(r for _, r in problems))

    def path(self, relative):
        result = (self.folder / relative).resolve()
        if not result.is_relative_to(self.folder):
            raise ValueError('Project asset is outside the project folder.')
        return result

    def set(self, key):
        """The panel set with this id (schema 3 addressed them as sets['L'] and sets['RGB'])."""
        for s in self.data['sets']:
            if s['id'] == key:
                return s
        raise KeyError(f'No panel set {key!r}.')

    def input_paths(self, key):
        return [str(Path(v).resolve()) if Path(v).is_absolute() else str(self.path(v))
                for v in self.set(key)['inputs']]

    def stream(self, name):
        """The build state of a stream: state, mosaic, error, …; for colour also the placement (phase 6: k, report,
        revision and the summary the renderer and interface read) or, for a project from before, legacy_match."""
        return self.data[name]

    def filters(self):
        """The colour stream's filter sets {R, G, B: set}, or {} when the colour is one RGB set."""
        return {s['filter']: s for s in self.data['sets'] if s.get('filter')}

    def colour_inputs(self):
        """The colour panels: the RGB set's, or {R, G, B: paths} of the filter sets."""
        if self.filters():
            return {f: self.input_paths(f) for f in FILTERS}
        return self.input_paths('RGB')

    def has_colour(self):
        c = self.colour_inputs()
        return all(c.values()) if isinstance(c, dict) else bool(c)

    def colour_optics(self):
        """The optics colour is placed with: the RGB set's, or the first filter set's that has a pixel scale."""
        sets = [self.filters()[f] for f in FILTERS] if self.filters() else [self.set('RGB')]
        return next((s['optics'] for s in sets if arcsec_px(s.get('optics', {}))), {})

    def set_colour_mode(self, mode):
        """'filters': the colour from three mono sets, R, G and B (the RGB set is emptied); 'rgb': from the RGB set
        (the filter sets are removed). Refused once colour is placed."""
        if mode not in ('rgb', 'filters'):
            raise ValueError('Colour comes from an RGB set or from R, G and B filter sets.')
        if self.data['colour'].get('mosaic'):
            raise ValueError('The colour is placed. Choose “Change panels or optics…” on it first.')
        if mode == 'filters':
            if self.set('RGB')['stream'] == 'both':
                raise ValueError('The colour set feeds both streams; let it feed colour only first.')
            rgb = self.set('RGB')
            rgb.update(inputs=[], skipped=[])
            rgb.pop('headers', None)
            for f in FILTERS:
                if f not in self.filters():
                    self.data['sets'].append(new_filter_set(f))
        else:
            self.data['sets'] = [s for s in self.data['sets'] if not s.get('filter')]
        self.data['colour']['error'] = None
        self.data['colour']['state'] = 'empty'
        self.refresh_state('colour')

    def sets_of(self, name):
        return [s for s in self.data['sets'] if s['stream'] == name]

    def feeding(self, name):
        """The sets whose panels a stream is built from: its own, and a set marked both (D9)."""
        return [s for s in self.data['sets'] if s['stream'] in (name, 'both')]

    def stream_of(self, key):
        stream = self.set(key)['stream']
        return self.data['colour' if stream == 'both' else stream]

    def refresh_state(self, name):
        """An unbuilt stream is ready when one of its sets has panels (filter colour: all three), empty otherwise."""
        st = self.data[name]
        if st['state'] in ('empty', 'ready'):
            ready = self.has_colour() if name == 'colour' and self.filters() else any(s['inputs'] for s in self.feeding(name))
            st['state'] = 'ready' if ready else 'empty'

    def add_set(self, stream, label):
        """A new luminance set (colour gets more sets with per-panel placement, phase 6). Ids are s2, s3, …"""
        if stream != 'luminance':
            raise ValueError('Only luminance sets can be added for now; colour has one set until phase 6.')
        taken = {s['id'] for s in self.data['sets']}
        key = next(f's{n}' for n in range(2, 1000) if f's{n}' not in taken)
        self.data['sets'].append(new_set(key, stream, str(label or f'Luminance {key[1:]}')[:120]))
        return key

    # ---------------------------------------------------------------- the schema-3 view, until phase 7

    @property
    def match(self):
        """What maps the colour image onto the luminance canvas: since phase 6 the placement summary (matrix = K, the
        colour canvas onto the canvas), else a schema-3 project's global match, kept until colour is placed."""
        c = self.data['colour']
        return c.get('placement') or c.get('legacy_match')

    @match.setter
    def match(self, value):
        c = self.data['colour']
        c['placement' if c.get('placement') or value is None else 'legacy_match'] = value
        if value is None:
            c['legacy_match'] = None

    @staticmethod
    def validate_geometry(g):
        if not isinstance(g, dict) or not set(GEOMETRY_KEYS) <= set(g) <= {*GEOMETRY_KEYS, 'crop'}:
            raise ValueError('Geometry is rotation, mirror, coverage and an optional crop.')
        r = g['rotation']
        if isinstance(r, bool) or not isinstance(r, (int, float)) or not math.isfinite(r) or not -180 <= r <= 180:
            raise ValueError('Rotation must be between -180 and 180 degrees.')
        if not isinstance(g['mirror'], bool):
            raise ValueError('Mirror must be on or off.')
        if g['coverage'] not in ('full', 'common'):
            raise ValueError('Choose full or common coverage.')
        # the area kept, [x0, y0, x1, y1] in px of the oriented full view (the preview rectangles' coordinates);
        # absent when nothing is cropped
        crop = g.get('crop')
        if crop is not None and (not isinstance(crop, list) or len(crop) != 4
                                 or any(isinstance(v, bool) or not isinstance(v, int) for v in crop)
                                 or crop[0] < 0 or crop[1] < 0 or crop[2]-crop[0] < 16 or crop[3]-crop[1] < 16):
            raise ValueError('A crop is x0, y0, x1 and y1 in view pixels, at least 16 pixels on each side.')

    @staticmethod
    def validate_view(v):
        if not isinstance(v, dict) or set(v) != set(VIEW_KEYS) or any(not isinstance(v[k], bool) for k in VIEW_KEYS):
            raise ValueError('Layer visibility must be on or off for luminance and colour.')

    def set_geometry(self, g):
        g = dict(self.data['geometry'], **g)
        self.validate_geometry(g)
        self.data['geometry'] = {k: g[k] for k in GEOMETRY_KEYS}
        if g.get('crop') is not None:
            self.data['geometry']['crop'] = g['crop']

    def set_view(self, v):
        v = dict(self.data['view'], **v)
        self.validate_view(v)
        self.data['view'] = {k: v[k] for k in VIEW_KEYS}

    def set_chain(self, doc, keep_previews=True):
        """A chain document from the editor: validated, stored without format and version; the preview rectangles
        stay the project's unless the document brings its own (an imported chain file)."""
        problems = chain.validate(doc)
        if problems:
            raise ValueError(' '.join(r if i is None else f'Block {i}: {r}' for i, r in problems))
        doc = chain.normalised(doc)
        if keep_previews:
            doc['previews'] = copy.deepcopy(self.data['chain'].get('previews', []))
        self.data['chain'] = chain_part(doc)

    @property
    def layers(self):
        """Layer visibility (schema 4's `view`)."""
        return dict(self.data['view'])

    def chain_doc(self):
        part = self.data['chain']
        if not all(k in part for k in ('protect_space', 'chains', 'previews')):
            return {}                                     # validate() then reports it
        return chain_doc(part)

    @staticmethod
    def validate_edits(edits):
        if not isinstance(edits, dict) or set(edits) != set(DEFAULT_EDITS):
            raise ValueError('Invalid layer adjustments.')
        for key, (lo, hi) in RANGES.items():
            v = edits[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
                raise ValueError(f'{key} must be between {lo} and {hi}.')
        if edits['coverage'] not in ('full', 'common'):
            raise ValueError('Choose full or common coverage.')
        if not isinstance(edits['mirror'], bool):
            raise ValueError('Mirror must be on or off.')
        if any(not isinstance(edits[k], bool) for k in ('l_visible', 'rgb_visible')):
            raise ValueError('Layer visibility must be on or off.')
        if edits['wavelet_kernel'] not in ('linear', 'b3'):
            raise ValueError('Choose linear or B3 wavelets.')
        biases = edits['wavelets']
        if not isinstance(biases, list) or len(biases) != 4 or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 3 for v in biases):
            raise ValueError('Use four wavelet amounts between 0 and 3.')

    def save(self):
        self.data['updated'] = now()
        self.data['revision'] += 1
        fd, name = tempfile.mkstemp(prefix='.project-', suffix='.json', dir=self.folder)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(self.data, f, indent=2, allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, self.folder / 'project.json')
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def public(self):
        """For the interface: the project as stored, with its folder and the active colour match."""
        return dict(copy.deepcopy(self.data), folder=str(self.folder), match=copy.deepcopy(self.match))
