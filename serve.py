"""Dev launcher for the Diascan setup UI with NiceGUI hot reload.

Why this exists rather than `python -m diascan.web`: NiceGUI's reload
(via uvicorn) captures ``sys.argv`` and re-executes the same command in
a worker process. When the original invocation is ``python -m
diascan.web``, ``sys.argv[0]`` becomes the absolute path to
``__main__.py`` — re-executing that path drops the package context, and
relative imports inside the package fail. A top-level launcher invoked
as ``python serve.py`` doesn't have that problem because we use
absolute imports below, and the worker re-runs the same script verbatim.

Run with:
    uv run python serve.py             # default: hot reload on
    DIASCAN_RELOAD=0 uv run python serve.py    # one-shot, no reload
"""
from diascan.web.app import main

# Include `__mp_main__` so the NiceGUI reload worker (re-imported via
# multiprocessing fork) also calls main(). Without it, the reload child
# imports this module but never starts the server.
if __name__ in {"__main__", "__mp_main__"}:
    main()
