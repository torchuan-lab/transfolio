#!/usr/bin/env python3
"""Render an editorial GIF from TransFolio's real offline CLI demo."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
W = 960
H = 560
BG, PANEL, BORDER, BAR = "#121110", "#1B1A18", "#2F2D29", "#23211E"
INK, MUTED, AMBER, GOLD = "#EDEAE3", "#9E978B", "#E09F5A", "#D6B484"
RED, GREEN, BLUE = "#F06449", "#46C987", "#78B7E6"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="docs/assets/transfolio-demo.gif")
    parser.add_argument("--dump-frames", metavar="DIR")
    args = parser.parse_args()
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        parser.error("Pillow is required for GIF rendering; install it with `python3 -m pip install Pillow`.")
    if not shutil.which("ffmpeg"):
        parser.error("ffmpeg is required for GIF encoding; install ffmpeg and rerun this command.")

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(PYTHONPATH=str(ROOT / "src"), GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")

    def cli(vault: Path, *args: str, human: bool = False) -> subprocess.CompletedProcess[str]:
        argv = [sys.executable, "-m", "knowledge_wiki", "--vault", str(vault), *args]
        if human:
            argv.append("--human")
        return subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)

    def data(vault: Path, *args: str) -> dict:
        p = cli(vault, *args)
        obj = json.loads(p.stdout)
        if p.returncode not in (0, 2):
            raise RuntimeError(f"CLI failed ({p.returncode}): {p.stderr}")
        return obj

    acts: list[tuple[str, str, list[str], str, int]] = []
    out_frames: list[tuple[Image.Image, float]] = []
    out_path = Path(args.out)
    dump = Path(args.dump_frames) if args.dump_frames else None
    if dump:
        dump.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="transfolio-gif-") as td:
        vault = Path(td) / "transfolio-demo-vault"
        demo_h = cli(vault, "demo", str(vault), human=True)
        assert demo_h.returncode == 0, demo_h.stderr
        proposals = data(vault, "proposals")
        assert proposals.get("ok") is True and proposals.get("data", {}).get("count") == 1
        pid = proposals["data"]["proposals"][0]["proposal_id"]
        a1 = []
        for line in demo_h.stdout.splitlines():
            if line.strip() == "Try Next":
                break
            if line.startswith("  Obsidian Open:") or line.startswith("    path:") or line.startswith("    review:") or "| commit:" in line:
                continue
            a1.append(line)
        assert any("Created Sources (3)" in line for line in a1)
        assert any("valid=True, coverage=1.0" in line for line in a1)
        acts.append(("1/4 · Demo Vault", "1/4 · DEMO VAULT", a1, "$ folio demo ./transfolio-demo-vault --human", 2400))

        prep = data(vault, "prepare", "hallucination-check", "--source", "demo-quantization-paper", "--title", "Hallucination Check")
        run_id = prep["data"]["run_id"]
        bad_dir = vault / "library" / "_gif-candidate"
        bad_dir.mkdir(parents=True)
        candidate, summary = bad_dir / "candidate.md", bad_dir / "changes.md"
        candidate.write_text('---\ntitle: Hallucination Check\nsummary: Altered quote.\ntags: [demo]\n---\n\nAccuracy was 99.9 percent [S1].\n\n## Sources\n- [S1] `demo-quantization-paper`: "Quantization retained 99.9 percent of accuracy at batch size 32."\n', encoding="utf-8")
        summary.write_text("Deliberate altered quote.\n", encoding="utf-8")
        bad = cli(vault, "seal", run_id, str(candidate), "--summary", str(summary), human=True)
        assert bad.returncode == 2, (bad.returncode, bad.stdout, bad.stderr)
        assert "QUOTE_NOT_FOUND" in bad.stderr and "L13:" in bad.stderr
        a2 = bad.stderr.strip().splitlines()
        for marker in ("Closest Lines:", "Details:"):
            if marker in a2:
                a2.insert(a2.index(marker), "")
        a2.append("")
        a2.append("[OK] Fabrication blocked deterministically before entering review or wiki/")
        acts.append(("2/4 · Hallucination Blocked", "2/4 · SEAL GATE", a2, f"$ folio seal {run_id} candidate.md --summary changes.md --human", 2800))

        review_p = cli(vault, "review", pid, human=True)
        assert review_p.returncode == 0, review_p.stderr
        a3 = [("  ! Dreaming status: revision_needed" if "Dreaming 诊断状态" in line else line) for line in review_p.stdout.splitlines()]
        a3 = [line for line in a3 if "Next Actions" not in line and "Approve & Publish:" not in line and "Reject:" not in line]
        real_seal = data(vault, "review", pid)["data"]["seal_sha256"]
        a3.append("Next: folio publish " + pid + " --revision 1 --seal " + real_seal[:12] + "...")
        acts.append(("3/4 · Dreaming Drift Review", "3/4 · REVIEW", a3, f"$ folio review {pid} --human", 2400))

        before = data(vault, "status")["data"]["git_head"]
        assert before
        search = cli(vault, "search", "quantization", human=True)
        assert search.returncode == 0, search.stderr
        for command in (("topics",), ("show", "local-inference")):
            assert data(vault, *command).get("ok") is True
        status_h = cli(vault, "status", human=True)
        assert status_h.returncode == 0, status_h.stderr
        after = data(vault, "status")["data"]["git_head"]
        assert before == after
        a4 = [*search.stdout.strip().splitlines(), "", "$ folio status --human",
              "  Vault:    ./transfolio-demo-vault", f"  Git HEAD: {after[:12]}", "  Summary:  3 sources | 1 published topics | 1 pending proposals | 0 subscriptions",
              "", f"[OK] Read-only Q&A verified: Git HEAD unchanged ({before[:12]} == {after[:12]})."]
        acts.append(("4/4 · Read-Only Q&A + Git Invariant", "4/4 · VERIFIED", a4, "$ folio search quantization --human", 2800))

    forbidden = ("/Users/", "/home/", "/private/tmp/", "/var/folders/", "/tmp/")
    def ascii_safe(value: str) -> str:
        value = (value.replace("—", " - ").replace("–", "-").replace("·", " | ")
                 .replace("‘", "'").replace("’", "'").replace("“", '"').replace("”", '"'))
        value = value.replace("  ", " ") if "—" in value else value
        return "".join(c if ord(c) < 128 else "?" for c in value)

    safe_acts = []
    for title, badge, lines, command, hold in acts:
        clean = []
        for line in [*([command] if command else []), *lines]:
            if line.lstrip().startswith("Vault Path:"):
                line = "  Vault Path:    ./transfolio-demo-vault"
            line = line.replace(str(vault), "./transfolio-demo-vault").replace(str(vault.resolve()), "./transfolio-demo-vault")
            line = ascii_safe(line).replace("?", "|") if "·" in line else ascii_safe(line)
            assert line.isascii(), line
            assert not any(p in line for p in forbidden), line
            clean.append(line)
        safe_acts.append((ascii_safe(title).replace("?", "-"), ascii_safe(badge).replace("?", "|"), clean, hold))

    regular = next((p for p in ("/Library/Fonts/SF-Mono-Regular.otf", "/System/Library/Fonts/Menlo.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf") if Path(p).exists()), None)
    bold = next((p for p in ("/Library/Fonts/SF-Mono-Bold.otf", "/System/Library/Fonts/Menlo.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf") if Path(p).exists()), regular)
    font = ImageFont.truetype(regular, 14) if regular else ImageFont.load_default()
    font_bold = ImageFont.truetype(bold, 14) if bold else ImageFont.load_default()
    title_font = ImageFont.truetype(bold, 13) if bold else ImageFont.load_default()
    def width(draw, text, f):
        return draw.textbbox((0, 0), text, font=f)[2]

    def wrap(draw, line, max_width, f):
        if line == "":
            return [""]
        leading = line[:len(line) - len(line.lstrip(" "))]
        content = line[len(leading):]
        words, result, part = content.split(" "), [], ""
        prefix = leading
        for word in words:
            trial = (part + " " + word).strip()
            if part and width(draw, prefix + trial, f) > max_width:
                result.append(prefix + part)
                prefix = leading + "  "
                part = word
            else:
                part = trial
        result.append(prefix + part)
        return result

    def color(line):
        if line.startswith("$"): return AMBER
        if "QUOTE_NOT_FOUND" in line or "99.9 percent" in line or "! Dreaming" in line: return RED
        if line.startswith(("- [S", "  - [S")): return BLUE
        if line.startswith("[OK]") or "valid=True" in line or "98.4 percent" in line or "Git HEAD unchanged" in line: return GREEN
        if line.startswith("[S") or "[S1]" in line or "[S2]" in line or "[S3]" in line: return BLUE
        if any(s in line for s in ("Created Sources", "Validated Digest", "Published Topic", "Pending Dreaming", "Closest Lines", "Details:", "Review Card", "Verified Citations", "Summary", "Warnings")): return GOLD
        if line.startswith("Error") or line.startswith("  !"): return RED
        if line.startswith("  "): return MUTED
        return INK

    def draw_frame(act_index, visible_count, command_visible, completed=False):
        title, badge, lines, _ = safe_acts[act_index]
        im = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(im)
        d.rounded_rectangle((18, 18, 942, 542), radius=14, fill=PANEL, outline=BORDER, width=1)
        d.rounded_rectangle((19, 19, 941, 57), radius=13, fill=BAR)
        for x, c in ((39, "#E05A47"), (58, "#E5B54F"), (77, "#47B56B")):
            d.ellipse((x, 32, x+10, 42), fill=c)
        center_title = "transfolio - local-first, citation-verified research wiki"
        d.text((W//2-width(d, center_title, title_font)//2, 31), center_title, font=title_font, fill=MUTED)
        badge_color = "#B9381F" if act_index == 1 else ("#1D6847" if act_index in (0, 2, 3) else "#3B3832")
        bw = width(d, badge, title_font) + 20
        d.rounded_rectangle((916-bw, 26, 916, 49), radius=9, fill=badge_color)
        d.text((926-bw, 31), badge, font=title_font, fill=INK)
        d.text((46, 72), title, font=font_bold, fill=GOLD)
        shown = lines[:visible_count]
        if command_visible:
            shown = [command_visible, "", *shown]
        wrapped = []
        wrapped_styles = []
        for logical_line in shown:
            line_color, is_bold = color(logical_line), logical_line.startswith("$")
            for wrapped_line in wrap(d, logical_line, 868, font_bold if is_bold else font):
                wrapped_styles.append((wrapped_line, line_color, is_bold))
        wrapped = [line for line, _, _ in wrapped_styles]
        line_h = 18
        body_top, body_bottom = 104, 502
        assert len(wrapped) * line_h <= body_bottom-body_top, f"Act {act_index+1} vertical overflow: {len(wrapped)} lines"
        y = body_top
        for line, line_color, is_bold in wrapped_styles:
            d.text((46, y), line, font=font_bold if is_bold else font, fill=line_color)
            y += line_h
        # Progress across four acts.
        d.rounded_rectangle((46, 516, 914, 522), radius=3, fill="#35322D")
        progress = ((act_index + (1 if completed else visible_count / max(1, len(lines)))) / 4)
        d.rounded_rectangle((46, 516, 46 + int(868*progress), 522), radius=3, fill=GREEN if act_index != 1 else RED)
        return im

    for i, (_, _, lines, hold) in enumerate(safe_acts):
        command = acts[i][3]
        # Progressive command typing.
        for fraction in (0.35, 0.68, 1.0):
            partial = command[:max(1, int(len(command)*fraction))]
            out_frames.append((draw_frame(i, 0, partial), .10))
        for n in range(1, len(lines)+1):
            out_frames.append((draw_frame(i, n, None), .12))
        final = draw_frame(i, len(lines), None, completed=True)
        if dump:
            final.save(dump / f"act{i+1}.png")
        out_frames.append((final, hold/1000))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="transfolio-gif-frames-") as frame_dir:
        frame_root = Path(frame_dir)
        concat = []
        for idx, (im, duration) in enumerate(out_frames, 1):
            name = f"frame_{idx:04d}.png"
            im.save(frame_root / name, optimize=True)
            concat.extend((f"file '{name}'", f"duration {duration:.2f}"))
        concat.append(f"file 'frame_{len(out_frames):04d}.png'")
        (frame_root / "frames.txt").write_text("\n".join(concat)+"\n", encoding="utf-8")
        palette = frame_root / "palette.png"
        subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "frames.txt", "-vf", "palettegen=max_colors=64:stats_mode=diff", "palette.png"], cwd=frame_root, capture_output=True, text=True, timeout=60, check=True)
        subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "frames.txt", "-i", "palette.png", "-lavfi", "paletteuse=dither=none", "-loop", "0", str(out_path.resolve())], cwd=frame_root, capture_output=True, text=True, timeout=60, check=True)
    size = out_path.stat().st_size
    print(f"GIF: {out_path} | {len(out_frames)} frames | {sum(d for _, d in out_frames):.2f}s | {size/1024:.1f} KB")
    if size > 500*1024:
        print("Warning: GIF exceeds the 500 KB target.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
