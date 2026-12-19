# LunarMosaic app

Build on macOS with the repository's Python environment:

```sh
python3 -m pip install pyinstaller
python3 -m PyInstaller --clean packaging/lunarmosaic.spec
```

The result is `dist/LunarMosaic.app` on macOS. The app runs the local browser interface and bundles the
LunarAtlas runtime used for north-up calculations. The **LunarAtlas** export destination uses the console receiver in the
installed LunarAtlas 1.2.1 or later. Set `LUNARATLAS_CLI` to the full path of `lunaratlas-cli` for a custom
installation. Other platforms can also expose this executable on PATH.

The export dialog previews the selected layer, size and canvas. LunarMosaic writes the 16-bit TIFF and its
handoff record in the project's `LunarAtlas` folder. Exporting the same revision with the same settings reopens
the TIFF with its LunarAtlas edits. Choose **Start a fresh copy** for a separate TIFF. The receiver reports its
status and file path. After a timeout, retry in the same session to query the existing delivery. The **Image file**
destination exports ordinary TIFF, PNG and JPEG files.

UTC is the median of the luminance panels' SharpCap timestamps when all are known and the range is at most
six hours. Mixed or incomplete times are left unknown. The output record also includes scale if available.
It omits source panel paths and observer location.
