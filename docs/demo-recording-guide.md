# Demo Recording Guide

## Reproducible Offline GIF

The primary recording is generated from the real TransFolio CLI in a disposable temporary Vault. The renderer sanitizes temporary paths before drawing, then uses Pillow and `ffmpeg` to produce the animated terminal preview. These are optional development tools; neither is required by the TransFolio core.

```bash
python3 -m pip install Pillow
# Install ffmpeg with your platform's package manager, if it is not available.
python3 scripts/render_demo_gif.py
python3 scripts/render_demo_gif.py --out docs/assets/transfolio-demo.gif --dump-frames /tmp/transfolio-frames
```

The `--dump-frames` option writes one completed PNG for each act so the typography and wrapping can be inspected independently.

## Terminal Recording Alternatives

Record the complete disposable walkthrough without exposing a personal Vault:

```bash
asciinema rec transfolio-demo.cast --command "python3 scripts/run_demo_walkthrough.py --paced"
agg transfolio-demo.cast transfolio-demo.gif
```

Alternatively, create a VHS tape that runs `python3 scripts/run_demo_walkthrough.py --paced` and captures its terminal output. Keep the window large enough to show the four acts and final `QUOTE_NOT_FOUND` repair hint. For a fast run without pauses, use `--fast`.

For Obsidian screenshots, create a fresh Vault with `folio demo` in a disposable directory. Show `wiki/local-inference.md` with its clickable citations and `reviews/<proposal>/1/review.md` with the Dreaming diff. Check the visible file tree, title bar, terminal, and image for personal paths, private Vault names, emails or unrelated notes before sharing.
