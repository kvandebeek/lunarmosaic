"""Windowed entry point for the packaged LunarMosaic application."""
import sys

# The tool scripts app.py runs as child processes (app.script): packaged, `LunarMosaic --script NAME ARGS…`.
SCRIPTS = ('mosaic_builder', 'colour_place', 'orient', 'lunaratlas')


def main():
    args = sys.argv[1:]
    if args[:1] == ['--script'] and len(args) > 1 and args[1] in SCRIPTS:
        import runpy
        sys.stdout.reconfigure(line_buffering=True)       # what `python -u` gave: the job log reads it line by line
        sys.stderr.reconfigure(line_buffering=True)
        sys.argv = [args[1] + '.py', *args[2:]]
        runpy.run_module(args[1], run_name='__main__', alter_sys=True)
        return
    from lunarmosaic import main as run
    run(args if args else ['app'])


if __name__ == '__main__':
    main()
