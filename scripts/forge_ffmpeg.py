#!/usr/bin/env python3
"""forge_ffmpeg — Phase 0.5 multi-clip reel composer for forge_ctl (stdlib only).

Renders each scene spec to normalized PPM frame runs, then composes them into
a single MP4 with ffmpeg (cut concat or fade/crossfade transitions, optional
procedural audio bed and bitmap HUD). Deterministic, atomic, temp-dir-clean.

Imported by scripts/forge_ctl.py via a local stdlib-only import that works
from any cwd.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))

from forge_ctl import (  # noqa: E402
    ForgeError,
    _audio_bed_filter,
    _cam_interp,
    _atomic_write,
    _load_json,
    _parse_resolution,
    _ppm,
    _require_regular_target,
    _resolve_write_target,
    _strict_ascii_int,
    _strict_choice,
    draw_hud,
    hud_lines_for,
    render_frame,
    validate_spec,
)

MAX_REEL_CLIPS = 8


def _load_specs(paths: list) -> list:
    if len(paths) < 2:
        raise ForgeError("compose-reel requires at least 2 scene specs")
    if len(paths) > MAX_REEL_CLIPS:
        raise ForgeError(f"compose-reel accepts at most {MAX_REEL_CLIPS} specs (got {len(paths)})")
    specs = []
    for p in paths:
        data = _load_json(p)
        errors = validate_spec(data, p)
        if errors:
            raise ForgeError(f"{p}: spec validation failed:\n  - " + "\n  - ".join(errors))
        if "sequencer" not in data:
            raise ForgeError(f"{p}: sequencer is required for compose-reel")
        specs.append(data)
    return specs


def _clip_geometry(spec: dict, scale: str | None) -> tuple:
    base_w, base_h = _parse_resolution(spec["sequencer"].get("resolution", "1920x1080"))
    if scale:
        s = scale.strip()
        if "x" in s.lower():
            sw, sh = _parse_resolution(s)
        else:
            sw = int(s)
            sh = max(2, int(round(sw * base_h / base_w)))
        w, h = sw, sh
    else:
        # Default 480p class matching the first clip's aspect, even dimensions.
        if base_h > base_w:
            h = 480
            w = max(2, int(round(480 * base_w / base_h)))
        else:
            w = 480
            h = max(2, int(round(480 * base_h / base_w)))
    return max(2, w - w % 2), max(2, h - h % 2)


def _render_clip_frames(spec, w, h, fps, n_frames, interp, overlay_hud, tmpdir: Path):
    seq = spec["sequencer"]
    duration = float(seq["durationSec"])
    for i in range(n_frames):
        t = duration * i / n_frames
        cam_pos, look_at = _cam_interp(seq, t, interp)
        buf = bytearray(render_frame(spec, w, h, cam_pos, look_at))
        if overlay_hud:
            draw_hud(buf, w, h, hud_lines_for(spec, i, n_frames, fps))
        (tmpdir / f"frame_{i:05d}.ppm").write_bytes(_ppm(w, h, bytes(buf)))


def cmd_compose_reel(args) -> int:
    specs = _load_specs(args.specs)
    fps = 24 if args.fps is None else _strict_ascii_int(args.fps, "--fps", 12, 60)
    max_frames = 1800 if args.max_frames_per_clip is None else _strict_ascii_int(
        args.max_frames_per_clip, "--max-frames-per-clip", 2, 1800
    )
    transition = _strict_choice(args.transition, "--transition", ("cut", "fade"))
    transition_sec = 0.5
    if args.transition_sec is not None:
        m = re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,3})?", args.transition_sec, re.ASCII)
        if not m:
            raise ForgeError("invalid --transition-sec: expected number in 0.2..2.0")
        transition_sec = float(m.group())
        if not (0.2 <= transition_sec <= 2.0):
            raise ForgeError("invalid --transition-sec: expected number in 0.2..2.0")
    crf = 23 if args.crf is None else _strict_ascii_int(args.crf, "--crf", 14, 35)
    bed = _strict_choice(args.audio_bed, "--audio-bed", ("none", "ambient", "pulse"))

    w, h = _clip_geometry(specs[0], args.scale)

    clips = []
    for spec in specs:
        seq = spec["sequencer"]
        clip_fps = int(seq["fps"])
        duration = float(seq["durationSec"])
        n = max(2, int(round(duration * fps)))
        n = min(n, max_frames)
        clips.append({"spec": spec, "frames": n, "duration": n / fps, "src_fps": clip_fps})

    total_duration = sum(c["duration"] for c in clips)
    if transition == "fade":
        # Each xfade overlaps transition_sec with the next clip.
        effective = total_duration - transition_sec * (len(clips) - 1)
        if effective <= 0.5:
            raise ForgeError(
                "compose-reel: clips too short for fade transition "
                f"(total {total_duration:.2f}s <= overlap {transition_sec * (len(clips) - 1):.2f}s)"
            )
    else:
        effective = total_duration

    out_abs = _resolve_write_target(args.out)
    if not out_abs.is_absolute():
        out_abs = Path.cwd() / out_abs
    orig_mode = _require_regular_target(out_abs)
    out_abs.parent.mkdir(parents=True, exist_ok=True)

    ffmpeg = shutil.which("ffmpeg")
    tmp_mp4 = out_abs.parent / f"{out_abs.name}.tmp{os.getpid()}.mp4"

    inputs = []
    for i, c in enumerate(clips):
        inputs += ["-framerate", str(fps), "-i", f"clip{i}_%05d.ppm"]
    if bed != "none":
        inputs += ["-f", "lavfi", "-i", _audio_bed_filter(bed, effective)]

    filter_parts = []
    for i in range(len(clips)):
        filter_parts.append(f"[{i}:v]fps={fps},scale={w}:{h},setsar=1,format=yuv420p[v{i}]")
    if transition == "cut":
        concat_in = "".join(f"[v{i}]" for i in range(len(clips)))
        filter_parts.append(f"{concat_in}concat=n={len(clips)}:v=1:a=0[outv]")
        vmap = ["-map", "[outv]"]
    else:
        # Smooth fade: xfade chain with fade-to-black-style crossfade.
        prev = "v0"
        offset = clips[0]["duration"] - transition_sec
        for i in range(1, len(clips)):
            outl = f"vx{i}" if i < len(clips) - 1 else "outv"
            filter_parts.append(
                f"[{prev}][v{i}]xfade=transition=fade:duration={transition_sec:.3f}:offset={offset:.3f}[{outl}]"
            )
            prev = outl
            offset += clips[i]["duration"] - transition_sec
        vmap = ["-map", "[outv]"]
    amap = []
    if bed != "none":
        amap = ["-map", f"{len(clips)}:a", "-c:a", "aac", "-b:a", "96k", "-shortest"]

    filtergraph = ";".join(filter_parts)
    cmd = [
        ffmpeg or "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        *inputs,
        "-filter_complex",
        filtergraph,
        *vmap,
        *amap,
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        str(crf),
        str(tmp_mp4),
    ]

    if args.dry_run:
        plan = {
            "clips": [
                {
                    "id": c["spec"].get("id"),
                    "frames": c["frames"],
                    "durationSec": round(c["duration"], 4),
                    "sourceFps": c["src_fps"],
                }
                for c in clips
            ],
            "fps": fps,
            "resolution": [w, h],
            "transition": transition,
            "transitionSec": transition_sec if transition == "fade" else None,
            "crf": crf,
            "overlayHud": bool(args.overlay_hud),
            "audioBed": bed,
            "effectiveDurationSec": round(effective, 4),
            "output": str(out_abs),
            "ffmpeg": cmd,
        }
        print(json.dumps(plan, indent=2))
        return 0

    if ffmpeg is None:
        raise ForgeError("ffmpeg not found on PATH (required for compose-reel)")

    with tempfile.TemporaryDirectory(prefix="forge_ctl_") as tmpdir:
        tmp = Path(tmpdir)
        for i, c in enumerate(clips):
            clipdir = tmp / f"c{i}"
            clipdir.mkdir()
            _render_clip_frames(
                c["spec"], w, h, fps, c["frames"], "linear", bool(args.overlay_hud), clipdir
            )
            for f in sorted(clipdir.glob("frame_*.ppm")):
                f.rename(tmp / f"clip{i}_{f.name[len('frame_'):]}")
        proc = subprocess.run(cmd, cwd=tmpdir, capture_output=True, timeout=600)
        if proc.returncode != 0:
            try:
                tmp_mp4.unlink()
            except OSError:
                pass
            tail = proc.stderr.decode("utf-8", "replace")[-800:]
            raise ForgeError(f"ffmpeg failed (exit {proc.returncode}): {tail}")

    try:
        if orig_mode is not None:
            os.chmod(tmp_mp4, orig_mode)
        os.replace(tmp_mp4, out_abs)
    except OSError as exc:
        try:
            tmp_mp4.unlink()
        except OSError:
            pass
        raise ForgeError(f"cannot install {out_abs}: {exc}") from exc
    size = out_abs.stat().st_size if out_abs.exists() else 0
    if size == 0:
        raise ForgeError(f"compose produced empty output: {out_abs} (0 bytes)")
    print(
        f"OK composed reel: {len(clips)} clips @ {w}x{h} fps{fps} "
        f"({sum(c['frames'] for c in clips)} source frames) -> {out_abs} ({size} bytes)"
    )
    return 0