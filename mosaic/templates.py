"""Chain templates and the application's own settings, kept in one folder on this computer (~/.lunarmosaic).

A template is a chain document — the luminance, colour and final blocks, the merge strength and the space
protection — saved under a name with the pixel scale (″/px) of the mosaic it was made on. Applying it to a mosaic
of another scale can fit it (fit()), so that the same detail on the Moon is treated:

    ratio = template ″/px ÷ mosaic ″/px      how many of this mosaic's pixels one template pixel spans

    unsharp mask radius, Gaussian blur sigma, the synthetic PSF's Airy radius,
    the dering radius, chroma blur and every limb fade          × ratio
    wavelet biases and grain protection                         moved log2(ratio) layers (layer i is 2^i px)

Fitting uses canvas pixels on every path. Amounts, strengths and other parameters independent of pixel size
keep their values. So do the noise-reduction blocks' layers, patch, search window and radius: they follow the
noise, which is per pixel at any scale. Templates omit preview rectangles and use automatic white-balance
references.

    templates/<name>.json   {format, version, name, saved, arcsec_px, chain}
    settings.json           {projects_folder}
"""
import copy
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile

import blocks as B
import chain

FORMAT, VERSION = 'lunarmosaic-template', 1
MAX_LAYERS = 8
SAME_SCALE = 0.03              # a scale within 3 % is the same scale: nothing to fit


def write_json(path, data):
    """Whole or not at all: a temporary file beside the target, then a rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.stem + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, allow_nan=False)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def clean_name(name):
    """A template's name, which is also its file name."""
    if not isinstance(name, str):
        raise ValueError('Give the template a name.')
    name = ' '.join(name.split())
    if not name:
        raise ValueError('Give the template a name.')
    if len(name) > 60 or name.startswith('.') or re.search(r'[\\/:*?"<>|\x00-\x1f]', name):
        raise ValueError('A template name is at most 60 characters, without / \\ : * ? " < > | and not starting '
                         'with a full stop.')
    return name


def clean_scale(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def validate_origin(origin):
    """The template metadata restored alongside the chain by Undo."""
    if origin is None:
        return None
    if (not isinstance(origin, dict) or not isinstance(origin.get('name'), str)
            or not isinstance(origin.get('pending'), bool) or 'arcsec_px' not in origin):
        raise ValueError('Invalid template record.')
    source, target = origin['arcsec_px'], origin.get('fitted_to')
    notes = origin.get('notes', [])
    if (any(v is not None and clean_scale(v) is None for v in (source, target))
            or (origin['pending'] and source is None)
            or not isinstance(notes, list) or any(not isinstance(n, str) for n in notes)):
        raise ValueError('Invalid template record.')
    return dict(name=origin['name'], arcsec_px=source, fitted_to=target, pending=origin['pending'], notes=notes)


def portable(doc):
    """The chain as a template holds it: validated, without what belongs to one image."""
    doc = chain.normalised(doc)
    doc['previews'] = []
    for path in chain.PATHS:
        for e in doc['chains'][path]:
            if e['type'] == 'white_balance':
                for key in ('background', 'white'):
                    e['params'][key] = {'mode': 'auto'}
    return doc


def _clamp(v, spec):
    lo = spec.lo if spec.lo is not None else -math.inf
    hi = spec.hi if spec.hi is not None else math.inf
    return round(min(hi, max(lo, v)), 4)


def shift_layers(values, shift, length):
    """Per-layer values moved `shift` layers coarser (finer when negative), linearly between layers; a layer the
    template did not have counts as zero."""
    out = []
    for j in range(length):
        x = j - shift
        i = math.floor(x)
        f = x - i
        a = values[i] if 0 <= i < len(values) else 0.0
        b = values[i + 1] if 0 <= i + 1 < len(values) else 0.0
        out.append(round(a * (1 - f) + b * f, 3))
    return out


def fit(doc, from_arcsec, to_arcsec):
    """(document, notes): `doc`, made at from_arcsec ″/px, for a mosaic at to_arcsec ″/px. Notes are sentences for
    the interface about what could not follow the scale."""
    doc, notes = copy.deepcopy(doc), []
    ratio = from_arcsec / to_arcsec
    if not math.isfinite(ratio) or ratio <= 0:
        raise ValueError('The template and canvas pixel scales give an invalid fit.')
    if abs(ratio - 1) <= SAME_SCALE:
        return doc, notes
    shift = math.log2(ratio)
    for path in chain.PATHS:
        for e in doc['chains'][path]:
            spec, p = B.BLOCKS[e['type']].params, e['params']
            if e.get('limb_fade_px'):
                e['limb_fade_px'] = round(e['limb_fade_px'] * ratio, 2)
                if not math.isfinite(e['limb_fade_px']):
                    raise ValueError('The fitted limb fade is too large.')
            if e['type'] == 'unsharp_mask':
                p['radius'] = _clamp(p['radius'] * ratio, spec['radius'])
            elif e['type'] == 'gaussian_blur':
                p['sigma'] = _clamp(p['sigma'] * ratio, spec['sigma'])
            elif e['type'] == 'saturation':
                p['chroma_blur_px'] = _clamp(p['chroma_blur_px'] * ratio, spec['chroma_blur_px'])
            elif e['type'] == 'deconvolution':
                p['dering_radius'] = _clamp(p['dering_radius'] * ratio, spec['dering_radius'])
                if p['psf'].get('kind') == 'synthetic':
                    p['psf']['airy_radius'] = round(min(100.0, max(1.0, p['psf']['airy_radius'] * ratio)), 3)
                else:
                    notes.append('The deconvolution PSF is an image file: it was not resized.')
            elif e['type'] == 'wavelets':
                n = len(p['biases'])
                wanted = max(1, math.ceil(n + shift - 1e-9)) if shift > 0 else n
                length = min(MAX_LAYERS, wanted)
                used = [i for i, v in enumerate(p['biases']) if v]
                if used and (used[-1] + shift > MAX_LAYERS - 1 + 1e-9):
                    notes.append(f'The wavelets\' coarsest layers fall beyond layer {MAX_LAYERS} at this scale and were dropped.')
                if used and used[0] + shift < -0.5:
                    notes.append('The wavelets\' finest layers are smaller than a pixel at this scale and were dropped.')
                lo, hi = spec['biases'].lo, spec['biases'].hi
                p['biases'] = [min(hi, max(lo, v)) for v in shift_layers(p['biases'], shift, length)]
                if p['denoise']:
                    p['denoise'] = [max(0.0, v) for v in shift_layers(p['denoise'], shift, length)]
    return chain.normalised(doc), notes


class Store:
    def __init__(self, folder):
        self.folder = Path(folder).expanduser()

    # ------------------------------------------------------------ settings

    @property
    def settings_path(self):
        return self.folder / 'settings.json'

    def settings(self):
        try:
            data = json.loads(self.settings_path.read_text('utf-8'))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def projects_folder(self):
        value = self.settings().get('projects_folder')
        return value if isinstance(value, str) and value else None

    def set_projects_folder(self, folder):
        data = self.settings()
        if folder:
            path = Path(folder).expanduser()
            if not path.is_absolute():
                raise ValueError('The default project folder needs its full path.')
            if not path.is_dir():
                raise ValueError('The default project folder does not exist.')
            data['projects_folder'] = str(path)
        else:
            data.pop('projects_folder', None)
        write_json(self.settings_path, data)

    # ------------------------------------------------------------ templates

    def path(self, name):
        return self.folder / 'templates' / f'{clean_name(name)}.json'

    def read(self, path):
        data = json.loads(Path(path).read_text('utf-8'))
        if not isinstance(data, dict) or data.get('format') != FORMAT:
            raise ValueError('This is not a LunarMosaic template.')
        if data.get('version') != VERSION:
            raise ValueError(f'Templates of version {data.get("version")!r} are not supported.')
        return dict(name=str(data.get('name') or Path(path).stem), saved=data.get('saved'),
                    arcsec_px=clean_scale(data.get('arcsec_px')), chain=chain.normalised(data.get('chain')))

    def list(self):
        out = []
        for path in sorted((self.folder / 'templates').glob('*.json'), key=lambda x: x.stem.lower()):
            if path.name.startswith('.'):
                continue
            try:
                t = self.read(path)
            except (OSError, ValueError, TypeError, KeyError):
                continue                                  # a damaged file is not offered; it stays on disk
            out.append(dict(name=path.stem, saved=t['saved'], arcsec_px=t['arcsec_px'],
                            blocks={k: len(t['chain']['chains'][k]) for k in chain.PATHS}))
        return out

    def load(self, name):
        path = self.path(name)
        if not path.is_file():
            raise ValueError(f'There is no template named {clean_name(name)}.')
        return self.read(path)

    def save(self, name, doc, arcsec_px=None, overwrite=False):
        path = self.path(name)
        if path.exists() and not overwrite:
            raise ValueError(f'A template named {path.stem} already exists.')
        write_json(path, dict(format=FORMAT, version=VERSION, name=path.stem,
                              saved=datetime.now(timezone.utc).isoformat(), arcsec_px=clean_scale(arcsec_px),
                              chain=portable(doc)))
        return path.stem

    def delete(self, name):
        self.path(name).unlink(missing_ok=True)
