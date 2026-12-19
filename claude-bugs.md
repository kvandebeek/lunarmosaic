# Claude bug report — LunarMosaic

Code review of 2026-12-19, on branch `impl/phase-8` with its uncommitted work: chain templates and the default
project folder (`mosaic/templates.py`), colour from R, G and B filter sets, "Change panels or optics…" (unbuild),
Quit, and the packaging changes. `mosaic/app.py` and `mosaic/project.py` were read in full.

Not re-audited: `moon_atlas/`, `mosaic/mosaic_builder.py`, `mosaic/mosaic_stages.py`.

The full test suite passed with every finding below present (`mosaic/tests/run_all.py`: 15 of 15 suites, 139
unittest tests), so none of them is covered by a test yet.

## Findings

| ID | Severity | Status | Summary |
|---|---|---|---|
| CLAUDE-01 | Medium | Open | Rebuilding the luminance leaves the colour unplaced but shown as built |
| CLAUDE-02 | Medium | Open | A template can be rescaled long after it was applied, over hand edits |
| CLAUDE-03 | Low | Open | The template fit skips the saturation block's `chroma_blur_px` on the final path |
| CLAUDE-04 | Low | Open | Setting the RGB set to `both` while filter sets exist saves a project that cannot be reopened (API only) |
| CLAUDE-05 | Low | Open | `/api/unbuild` applies half of a request that fails (API only) |
| CLAUDE-06 | Low | Open | `/api/chain` stores the client's `template` record unchecked (API only) |
| CLAUDE-07 | Low | Open | Duplicate panel file names in `colour_place.py` can silently lose a panel |
| CLAUDE-08 | Hygiene | Open | `build/` and `dist/` are tracked in git |

"Reproduced" below means a script ran against the code and showed the behaviour. "By reading" means the code
path was traced but not run.

### CLAUDE-01 — rebuilding the luminance leaves the colour unplaced but shown as built

Reproduced.

1. On a project with luminance built and colour placed, choose "Change panels or optics…" on a luminance set.
   The page sends `/api/unbuild` with `streams: ['luminance']` only.
2. `Project.forget('luminance')` (`mosaic/project.py:287`) sets the colour's `placement` and `legacy_match` to
   None, but keeps the colour stream's `mosaic`, `state='built'`, `report` and `summary`.
3. Build again. `Application.build()` skips any stream that still has a mosaic (`mosaic/app.py:447`), so the
   colour is not placed onto the new luminance canvas.

Result: the Build page still says "Placed · N placed", the workspace says "Colour not placed", "Build both" is
disabled, and the colour sets stay locked. The confirm dialog had promised "build again afterwards". The colour
canvas on disk belongs to the old luminance canvas. The user can recover with "Place colour" in the workspace.

The same path runs when `Project.open` finds the luminance mosaic file missing.

Suggested fix: unbuilding (or forgetting) the luminance also unbuilds the colour.

### CLAUDE-02 — a template can be rescaled long after it was applied, over hand edits

By reading.

1. `#template-fit` is disabled when the mosaic's pixel scale is unknown, but it stays checked, so
   `applyTemplate()` in `mosaic/ui/mosaic.js` sends `fit: true`.
2. `apply_template` sets `pending=True` whenever the scale is unknown (`mosaic/app.py:1089`), also on a mosaic
   that is already built without optics. The page then shows "to be fitted when the luminance is built"
   indefinitely.
3. Block edits through `/api/chain` do not clear `pending`; only `import_chain` removes the template record.
4. If the user later adds optics and rebuilds, `fit_pending_template` (`mosaic/app.py:1093`) multiplies every
   radius and shifts the wavelet layers of the current chain, which by then may be tuned by hand.

Suggested fix: set `pending` only when the luminance is not built yet, and clear it on the first chain edit.

### CLAUDE-03 — the template fit skips `chroma_blur_px`

Reproduced: fitting from 1.0 to 0.5 ″/px turns a final-path Gaussian blur of 4 px into 8 px, and leaves a
saturation block's `chroma_blur_px` of 4 px at 4 px.

`templates.fit()` (`mosaic/templates.py:113`) handles unsharp mask, Gaussian blur, deconvolution and wavelets.
The saturation block is allowed on the final path and its `chroma_blur_px` is a size in pixels
(`mosaic/blocks.py:229`). The module docstring says tone and colour blocks do not depend on the pixel size; this
parameter does.

### CLAUDE-04 — `both` with filter sets saves a project that cannot be reopened

Reproduced. API only: the page disables the checkbox when filter sets exist.

`sets_op` `update` with `stream: 'both'` on the RGB set (`mosaic/app.py:645`) does not check for filter sets.
`Project.save()` does not validate, so the project is written. On the next open, `validate()` refuses it:
"Colour comes from the RGB set or from the R, G and B filter sets, not both."

### CLAUDE-05 — `/api/unbuild` applies half of a failing request

Reproduced. API only: the page sends only streams that are built.

`/api/unbuild` with `['luminance', 'colour']` when the colour is not built forgets the luminance in memory, then
raises "This mosaic is not built." before `self.scene = None` and `p.save()` (`mosaic/app.py:1466`). The open
project is changed in memory, unsaved, with a scene that still reads the forgotten mosaic; the next save of any
kind persists it.

Suggested fix: check every name before changing anything.

### CLAUDE-06 — `/api/chain` stores the client's `template` record unchecked

The `TypeError` is reproduced; its effect on a build is by reading. API only.

`/api/chain` writes `o['template']` into the project as given (`mosaic/app.py:1503`). With `pending: true` and a
non-numeric `arcsec_px`, `fit_pending_template` raises `TypeError`, and it catches only `ValueError`. It runs
inside the luminance build after the mosaic is written, so the build would be marked failed.

### CLAUDE-07 — duplicate panel file names in `colour_place.py`

By reading `mosaic/colour_place.py:645`.

A panel is keyed by its file name without the folder. A second file of the same name is renamed
`<filter>/<name>`; in RGB mode the filter is None, so the key is `None/<name>`. A third duplicate in RGB mode, or
a second one within the same filter set, gets the same key again and replaces the earlier panel without a
message.

### CLAUDE-08 — `build/` and `dist/` are tracked

906 files, 324 MB of PyInstaller output are in git, and every rebuild dirties the working tree. Add both folders
to `.gitignore` and run `git rm -r --cached build dist`.

## Checked and sound

- The `scale_estimate` change in `colour_place.py` (`* A[0, 0]` instead of `/ A[0, 0]`) is correct: one panel
  pixel is scale · g · f canvas pixels.
- Frozen-app paths: the `_MEIPASS` root, the `--script` launcher, and the data folder kept outside the bundle.
- Template files are written atomically, and a template name cannot leave the templates folder.
- Mono panels are refused in the RGB set on both the upload path and the folder path.
