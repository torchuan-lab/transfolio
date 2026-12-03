# Demo Recording Guide

Record the complete disposable walkthrough without exposing a personal Vault:

```bash
asciinema rec transfolio-demo.cast --command "python3 scripts/run_demo_walkthrough.py --paced"
agg transfolio-demo.cast transfolio-demo.gif
```

Alternatively, create a VHS tape that runs `python3 scripts/run_demo_walkthrough.py --paced` and captures its terminal output. Keep the window large enough to show the four acts and final `QUOTE_NOT_FOUND` repair hint. For a fast run without pauses, use `--fast`.

For Obsidian screenshots, create a fresh Vault with `wiki demo` in a disposable directory. Show `wiki/local-inference.md` with its clickable citations and `reviews/<proposal>/1/review.md` with the Dreaming diff. Check the visible file tree, title bar, terminal, and image for personal paths, private Vault names, emails or unrelated notes before sharing.
