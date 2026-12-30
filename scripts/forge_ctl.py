#!/usr/bin/env python3
"""forge_ctl — Talos Forge Lab engine-agnostic Phase 0 CLI.

Validates scene specs against shared/schemas/scene-spec.schema.json,
generates an offline interactive HTML 3D previewer, renders MP4 camera
previews via system ffmpeg, and compiles deterministic Talos IR stubs.

Python stdlib only. Exit codes: 0 ok, 1 validation/IO error, 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_INPUT_BYTES = 16 * 1024 * 1024  # 16 MB

ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

TRACKS = ("game-forge", "cinema-lab", "twin-studio")
SKIES = ("clear-day", "sunset", "night", "overcast", "studio")
WEATHERS = ("none", "rain", "fog", "snow")
KINDS = ("primitive", "gltf", "light", "camera", "spawn", "goal", "poi")
SHAPES = ("box", "sphere", "plane", "cylinder", "capsule")
PHYSICS = ("none", "static", "dynamic", "kinematic")
RESOLUTIONS = ("1080x1920", "1920x1080", "1280x720", "1080x1080")
ASSERTION_KINDS = (
    "reach_goal",
    "no_fall_through",
    "fps_floor",
    "screenshot_diff",
    "no_collision_trap",
)

ROOT_KEYS = {
    "version",
    "id",
    "track",
    "title",
    "environment",
    "entities",
    "sequencer",
    "playtestAssertions",
}
ENV_KEYS = {"sky", "weather", "ocean", "gravity"}
ENTITY_KEYS = {
    "name",
    "kind",
    "shape",
    "assetPath",
    "position",
    "rotationDeg",
    "scale",
    "color",
    "physics",
    "tags",
}
SEQ_KEYS = {"durationSec", "fps", "resolution", "keyframes"}
KEYFRAME_KEYS = {"t", "cameraPos", "lookAt"}
ASSERTION_KEYS = {"id", "description", "kind", "timeoutSec"}


class ForgeError(Exception):
    """User-facing error: reported as a clean `ERROR:` line on stderr."""


# ---------------------------------------------------------------------------
# Hardened I/O helpers
# ---------------------------------------------------------------------------


def _reject_surrogates(raw: str, what: str) -> None:
    """Reject lone-surrogate paths before any disk access."""
    try:
        raw.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise ForgeError(f"{what}: path contains lone surrogate characters") from None


def _expanduser_strict(raw: str, what: str) -> str:
    """expanduser that rejects lone surrogates and unknown users (~nosuchuser)."""
    _reject_surrogates(raw, what)
    try:
        expanded = os.path.expanduser(raw)
    except (RuntimeError, KeyError, OSError, ValueError):
        expanded = raw
    if expanded == raw and raw.startswith("~"):
        # expanduser left ~user intact: unknown user on POSIX (no exception raised)
        user = raw[1:].split("/", 1)[0]
        if user:
            try:
                import pwd

                pwd.getpwnam(user)
            except (ImportError, KeyError):
                raise ForgeError(f"{what}: unknown user in path ~{user}") from None
    return expanded


def _safe_expand_path(raw: str) -> str:
    """expanduser that never explodes on unknown users (~nosuchuser)."""
    _reject_surrogates(raw, "path")
    try:
        return os.path.expanduser(raw)
    except (RuntimeError, KeyError, OSError, ValueError):
        return raw


def _resolve_write_target(raw_path: str) -> Path:
    """Resolve an output path for atomic writing.

    Rejects lone surrogates and unknown users up front, follows symlinks to
    the real target (so the link itself survives os.replace), and rejects
    symlink-to-directory. Callers must additionally reject non-regular
    targets before writing.
    """
    expanded = _expanduser_strict(raw_path, "--out")
    p = Path(expanded)
    if p.is_symlink():
        resolved = p.resolve(strict=False)
        if resolved.is_dir():
            raise ForgeError(f"{raw_path}: symlink resolves to a directory")
        return resolved
    return p


def _require_regular_target(target: Path) -> int | None:
    """Return existing file mode (or None if absent); reject non-regular files."""
    if not os.path.lexists(target):
        return None
    try:
        st = os.stat(target)
    except OSError as exc:
        raise ForgeError(f"cannot stat {target}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ForgeError(f"{target}: output path is not a regular file (directory/FIFO/device)")
    return stat.S_IMODE(st.st_mode)


def _safe_read_utf8_text(path_str: str) -> str:
    """Read a regular file as strict UTF-8 with a hard size cap."""
    p = Path(_safe_expand_path(path_str))
    try:
        st = p.stat()
    except OSError as exc:
        raise ForgeError(f"cannot stat {path_str}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ForgeError(f"{path_str}: not a regular file")
    if st.st_size > MAX_INPUT_BYTES:
        raise ForgeError(
            f"{path_str}: file too large ({st.st_size} bytes > {MAX_INPUT_BYTES} limit)"
        )
    try:
        data = p.read_bytes()
    except OSError as exc:
        raise ForgeError(f"cannot read {path_str}: {exc}") from exc
    if len(data) > MAX_INPUT_BYTES:
        raise ForgeError(f"{path_str}: file too large ({len(data)} bytes)")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ForgeError(f"{path_str}: invalid UTF-8 ({exc})") from exc


def _atomic_write(target: Path, data: bytes) -> None:
    """Atomically write bytes: temp file inside target.parent + os.replace,
    preserve existing file mode, reject non-regular targets."""
    if target.is_dir():
        raise ForgeError(f"{target}: output path is a directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = _require_regular_target(target)
    tmp = target.parent / f"{target.name}.tmp{os.getpid()}"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _sanitize_echo(text: str, limit: int = 240) -> str:
    """Truncate and escape control characters in raw argparse input echoes."""
    clipped = text[:limit]
    out = []
    for ch in clipped:
        if ch.isprintable():
            out.append(ch)
        else:
            out.append(f"\\x{ord(ch):02x}")
    if len(text) > limit:
        out.append("...")
    return "".join(out)


class _SafeArgumentParser(argparse.ArgumentParser):
    """ArgumentParser with allow_abbrev forced off and sanitized errors."""

    def __init__(self, *args, **kwargs):
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)

    def error(self, message: str):  # noqa: D102
        safe = _sanitize_echo(message)
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: error: {safe}\n")
        raise SystemExit(2)


# ---------------------------------------------------------------------------
# JSON loading (traceback-free on hostile input)
# ---------------------------------------------------------------------------


def _iter_strings(data):
    stack = [data]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            yield cur
        elif isinstance(cur, dict):
            stack.extend(cur.keys())
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def _load_json(path_str: str):
    text = _safe_read_utf8_text(path_str)

    def reject_constant(tok: str):
        raise ForgeError(f"{path_str}: non-finite JSON constant {tok}")

    def reject_duplicate_keys(pairs):
        obj = {}
        for k, v in pairs:
            if k in obj:
                raise ForgeError(f"{path_str}: duplicate JSON key: {k}")
            obj[k] = v
        return obj

    try:
        data = json.loads(
            text, parse_constant=reject_constant, object_pairs_hook=reject_duplicate_keys
        )
    except ForgeError:
        raise
    except json.JSONDecodeError as exc:
        raise ForgeError(f"{path_str}: invalid JSON ({exc})") from exc
    except (ValueError, RecursionError) as exc:
        raise ForgeError(f"{path_str}: malformed JSON ({exc})") from exc
    for s in _iter_strings(data):
        if any("\ud800" <= ch <= "\udfff" for ch in s):
            raise ForgeError(f"{path_str}: lone surrogate in JSON string")
    return data


# ---------------------------------------------------------------------------
# Schema validation (scene-spec.schema.json, strict)
# ---------------------------------------------------------------------------


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _finite(v) -> bool:
    return _is_num(v) and math.isfinite(v)


def _check_vec3(errors, label, value, required=True, positive=False):
    if value is None:
        if required:
            errors.append(f"{label}: required 3-element array")
        return False
    if not isinstance(value, list) or len(value) != 3:
        errors.append(f"{label}: must be a 3-element array")
        return False
    ok = True
    for i, v in enumerate(value):
        if not _finite(v):
            errors.append(f"{label}[{i}]: must be a finite number (got {type(v).__name__})")
            ok = False
        elif positive and v <= 0:
            errors.append(f"{label}[{i}]: must be positive (got {v!r})")
            ok = False
    return ok


def validate_spec(data, label: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return [f"{label}: top-level JSON must be an object"]

    unknown = set(data) - ROOT_KEYS
    for key in sorted(unknown):
        errors.append(f"{label}: unexpected top-level key '{key}' (additionalProperties: false)")
    for key in ("version", "id", "track", "title", "environment", "entities"):
        if key not in data:
            errors.append(f"{label}: missing required key '{key}'")

    if "version" in data and (not isinstance(data["version"], str) or data["version"] != "1.0"):
        errors.append(f"{label}: version must be the string \"1.0\"")
    if "id" in data:
        if not isinstance(data["id"], str) or not ID_RE.match(data["id"]):
            errors.append(f"{label}: id {data['id']!r} violates ^[a-z0-9][a-z0-9_-]{{1,63}}$")
    if "track" in data and data["track"] not in TRACKS:
        errors.append(f"{label}: track {data['track']!r} not in {list(TRACKS)}")
    if "title" in data:
        t = data["title"]
        if not isinstance(t, str) or not (1 <= len(t) <= 120):
            errors.append(f"{label}: title must be a string of length 1..120")

    env = data.get("environment")
    if env is not None:
        if not isinstance(env, dict):
            errors.append(f"{label}: environment must be an object")
        else:
            for key in sorted(set(env) - ENV_KEYS):
                errors.append(f"{label}.environment: unexpected key '{key}'")
            if "sky" not in env:
                errors.append(f"{label}.environment: missing required key 'sky'")
            elif env["sky"] not in SKIES:
                errors.append(f"{label}.environment.sky {env['sky']!r} not in {list(SKIES)}")
            if "weather" in env and env["weather"] not in WEATHERS:
                errors.append(f"{label}.environment.weather {env['weather']!r} not in {list(WEATHERS)}")
            if "ocean" in env and not isinstance(env["ocean"], bool):
                errors.append(f"{label}.environment.ocean must be a boolean")
            if "gravity" in env and not _finite(env["gravity"]):
                errors.append(f"{label}.environment.gravity must be a finite number")

    entities = data.get("entities")
    if entities is not None:
        if not isinstance(entities, list) or len(entities) < 1:
            errors.append(f"{label}: entities must be a non-empty array")
        else:
            seen_names: set[str] = set()
            for i, ent in enumerate(entities):
                el = f"{label}.entities[{i}]"
                if not isinstance(ent, dict):
                    errors.append(f"{el}: must be an object")
                    continue
                for key in sorted(set(ent) - ENTITY_KEYS):
                    errors.append(f"{el}: unexpected key '{key}' (additionalProperties: false)")
                for key in ("name", "kind", "position"):
                    if key not in ent:
                        errors.append(f"{el}: missing required key '{key}'")
                name = ent.get("name")
                if "name" in ent:
                    if not isinstance(name, str) or len(name) < 1:
                        errors.append(f"{el}.name: must be a non-empty string")
                    elif name in seen_names:
                        errors.append(f"{el}.name: duplicate entity name '{name}'")
                    else:
                        seen_names.add(name)
                kind = ent.get("kind")
                if "kind" in ent and kind not in KINDS:
                    errors.append(f"{el}.kind {kind!r} not in {list(KINDS)}")
                if "shape" in ent:
                    if ent["shape"] not in SHAPES:
                        errors.append(f"{el}.shape {ent['shape']!r} not in {list(SHAPES)}")
                if kind == "primitive" and "shape" not in ent:
                    errors.append(f"{el}: kind 'primitive' requires 'shape'")
                if "assetPath" in ent:
                    ap = ent["assetPath"]
                    if not isinstance(ap, str) or not ap:
                        errors.append(f"{el}.assetPath: must be a non-empty string")
                    elif ".." in re.split(r"[/\\]", ap):
                        errors.append(f"{el}.assetPath: path traversal '..' rejected ({ap!r})")
                    elif (
                        ap.startswith("/")
                        or ap.startswith("\\")
                        or Path(ap).is_absolute()
                        or re.match(r"^[A-Za-z]:", ap)
                        or ":" in ap.split("/", 1)[0]
                    ):
                        errors.append(f"{el}.assetPath: absolute path rejected ({ap!r})")
                if kind == "gltf" and "assetPath" not in ent:
                    errors.append(f"{el}: kind 'gltf' requires 'assetPath'")
                _check_vec3(errors, f"{el}.position", ent.get("position"))
                if "rotationDeg" in ent:
                    _check_vec3(errors, f"{el}.rotationDeg", ent["rotationDeg"])
                if "scale" in ent:
                    _check_vec3(errors, f"{el}.scale", ent["scale"], positive=True)
                if "color" in ent and (
                    not isinstance(ent["color"], str) or not COLOR_RE.match(ent["color"])
                ):
                    errors.append(f"{el}.color {ent['color']!r} violates ^#RRGGBB$")
                if "physics" in ent and ent["physics"] not in PHYSICS:
                    errors.append(f"{el}.physics {ent['physics']!r} not in {list(PHYSICS)}")
                if "tags" in ent:
                    tags = ent["tags"]
                    if not isinstance(tags, list) or any(
                        not isinstance(t, str) or not t for t in tags
                    ):
                        errors.append(f"{el}.tags: must be an array of non-empty strings")

    seq = data.get("sequencer")
    duration = None
    if seq is not None:
        if not isinstance(seq, dict):
            errors.append(f"{label}.sequencer: must be an object")
        else:
            for key in sorted(set(seq) - SEQ_KEYS):
                errors.append(f"{label}.sequencer: unexpected key '{key}'")
            for key in ("durationSec", "fps", "keyframes"):
                if key not in seq:
                    errors.append(f"{label}.sequencer: missing required key '{key}'")
            if "durationSec" in seq:
                d = seq["durationSec"]
                if not _finite(d) or not (0 < d <= 600):
                    errors.append(f"{label}.sequencer.durationSec: must be in (0, 600]")
                else:
                    duration = float(d)
            if "fps" in seq:
                f = seq["fps"]
                if not isinstance(f, int) or isinstance(f, bool) or not (12 <= f <= 120):
                    errors.append(f"{label}.sequencer.fps: must be an integer in [12, 120]")
            if "resolution" in seq and seq["resolution"] not in RESOLUTIONS:
                errors.append(f"{label}.sequencer.resolution {seq['resolution']!r} not in {list(RESOLUTIONS)}")
            kfs = seq.get("keyframes")
            if kfs is not None:
                if not isinstance(kfs, list) or len(kfs) < 2:
                    errors.append(f"{label}.sequencer.keyframes: must be an array of >= 2 keyframes")
                else:
                    prev_t = None
                    for i, kf in enumerate(kfs):
                        kl = f"{label}.sequencer.keyframes[{i}]"
                        if not isinstance(kf, dict):
                            errors.append(f"{kl}: must be an object")
                            continue
                        for key in sorted(set(kf) - KEYFRAME_KEYS):
                            errors.append(f"{kl}: unexpected key '{key}'")
                        for key in ("t", "cameraPos", "lookAt"):
                            if key not in kf:
                                errors.append(f"{kl}: missing required key '{key}'")
                        if "t" in kf:
                            t = kf["t"]
                            if not _finite(t) or t < 0:
                                errors.append(f"{kl}.t: must be a finite number >= 0")
                            else:
                                if duration is not None and t > duration:
                                    errors.append(f"{kl}.t: {t} exceeds durationSec {duration}")
                                if prev_t is not None and t <= prev_t:
                                    errors.append(
                                        f"{kl}.t: {t} must be strictly increasing (prev {prev_t})"
                                    )
                                else:
                                    prev_t = t
                        if "cameraPos" in kf:
                            _check_vec3(errors, f"{kl}.cameraPos", kf["cameraPos"])
                        if "lookAt" in kf:
                            _check_vec3(errors, f"{kl}.lookAt", kf["lookAt"])

    assertions = data.get("playtestAssertions")
    if assertions is not None:
        if not isinstance(assertions, list):
            errors.append(f"{label}.playtestAssertions: must be an array")
        else:
            seen_ids: set[str] = set()
            for i, a in enumerate(assertions):
                al = f"{label}.playtestAssertions[{i}]"
                if not isinstance(a, dict):
                    errors.append(f"{al}: must be an object")
                    continue
                for key in sorted(set(a) - ASSERTION_KEYS):
                    errors.append(f"{al}: unexpected key '{key}' (additionalProperties: false)")
                for key in ("id", "description", "kind"):
                    if key not in a:
                        errors.append(f"{al}: missing required key '{key}'")
                aid = a.get("id")
                if "id" in a:
                    if not isinstance(aid, str) or not aid:
                        errors.append(f"{al}.id: must be a non-empty string")
                    elif aid in seen_ids:
                        errors.append(f"{al}.id: duplicate assertion id '{aid}'")
                    else:
                        seen_ids.add(aid)
                if "description" in a and (
                    not isinstance(a["description"], str) or not a["description"]
                ):
                    errors.append(f"{al}.description: must be a non-empty string")
                if "kind" in a and a["kind"] not in ASSERTION_KINDS:
                    errors.append(f"{al}.kind {a['kind']!r} not in {list(ASSERTION_KINDS)}")
                if "timeoutSec" in a:
                    to = a["timeoutSec"]
                    if not _finite(to) or not (0 < to <= 300):
                        errors.append(f"{al}.timeoutSec: must be in (0, 300]")

    return errors


def _discover_all_specs() -> list[Path]:
    return sorted((REPO_ROOT / "tracks").glob("*/specs/*.scene.json"))


# ---------------------------------------------------------------------------
# Shared 3D geometry (pure stdlib)
# ---------------------------------------------------------------------------


def _hex_rgb(color, default):
    if isinstance(color, str) and COLOR_RE.match(color):
        return (int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16))
    return default


def _entity_color(ent):
    defaults = {
        "light": (255, 244, 214),
        "spawn": (56, 176, 0),
        "goal": (255, 214, 10),
        "poi": (0, 180, 216),
        "gltf": (166, 138, 100),
    }
    return _hex_rgb(ent.get("color"), defaults.get(ent.get("kind"), (170, 170, 180)))


SKY_GRADIENTS = {
    "clear-day": ((120, 190, 240), (205, 232, 248)),
    "sunset": ((255, 140, 66), (58, 30, 92)),
    "night": ((8, 10, 38), (32, 34, 74)),
    "overcast": ((158, 160, 170), (212, 214, 220)),
    "studio": ((38, 38, 48), (92, 92, 104)),
}
SKY_SUN = {
    "clear-day": ((0.45, 0.8, 0.4), 1.0),
    "sunset": ((0.8, 0.25, 0.5), 0.9),
    "night": ((0.2, 0.3, 0.9), 0.35),
    "overcast": ((0.3, 0.9, 0.3), 0.6),
    "studio": ((0.4, 0.7, 0.6), 0.8),
}


def _norm(v):
    x, y, z = v
    m = math.sqrt(x * x + y * y + z * z)
    if m < 1e-12:
        return (0.0, 0.0, 1.0)
    return (x / m, y / m, z / m)


def _cross(a, b):
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _scale_v(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def _box_faces(pos, scl, color):
    px, py, pz = pos
    hx, hy, hz = scl[0] / 2, scl[1] / 2, scl[2] / 2
    c = [
        (px - hx, py - hy, pz - hz),
        (px + hx, py - hy, pz - hz),
        (px + hx, py + hy, pz - hz),
        (px - hx, py + hy, pz - hz),
        (px - hx, py - hy, pz + hz),
        (px + hx, py - hy, pz + hz),
        (px + hx, py + hy, pz + hz),
        (px - hx, py + hy, pz + hz),
    ]
    idx = [
        (0, 1, 2, 3),
        (5, 4, 7, 6),
        (4, 0, 3, 7),
        (1, 5, 6, 2),
        (4, 5, 1, 0),
        (3, 2, 6, 7),
    ]
    return [( [c[i] for i in f], color) for f in idx]


def _plane_faces(pos, scl, color):
    px, py, pz = pos
    hx, hz = scl[0] / 2, scl[2] / 2
    pts = [
        (px - hx, py, pz - hz),
        (px + hx, py, pz - hz),
        (px + hx, py, pz + hz),
        (px - hx, py, pz + hz),
    ]
    return [(pts, color)]


def _prism_faces(pos, scl, color, sides=8):
    px, py, pz = pos
    r, hh = scl[0], scl[1]
    ring_b, ring_t = [], []
    for k in range(sides):
        ang = 2 * math.pi * k / sides
        x, z = px + r * math.cos(ang), pz + r * math.sin(ang)
        ring_b.append((x, py - hh, z))
        ring_t.append((x, py + hh, z))
    faces = []
    for k in range(sides):
        k2 = (k + 1) % sides
        faces.append(([ring_b[k], ring_b[k2], ring_t[k2], ring_t[k]], color))
    faces.append((list(reversed(ring_b)), color))
    faces.append((ring_t, color))
    return faces


def _entity_primitives(ent):
    """Return (faces, spheres) for one entity. faces: [(pts3, rgb)], spheres: [(center, radius, rgb)]."""
    pos = tuple(float(v) for v in ent.get("position", [0, 0, 0]))
    scl = tuple(float(v) for v in ent.get("scale", [1, 1, 1]))
    color = _entity_color(ent)
    kind = ent.get("kind")
    shape = ent.get("shape")
    if kind == "light":
        return [], [(pos, max(scl) * 0.35 + 0.15, color)]
    if kind in ("spawn", "goal", "poi"):
        return [], [(pos, 0.35, color)]
    if shape == "box" or kind in ("spawn", "goal", "poi", "gltf"):
        return _box_faces(pos, scl if kind != "gltf" else (max(scl),) * 3, color), []
    if shape == "plane":
        return _plane_faces(pos, scl, color), []
    if shape == "cylinder":
        return _prism_faces(pos, scl, color), []
    if shape == "capsule":
        faces = _prism_faces(pos, (scl[0], max(scl[1] - scl[0], 0.01), scl[2]), color)
        r = scl[0]
        spheres = [
            (_add(pos, (0, (scl[1] - r) / 2, 0)), r, color),
            (_sub(pos, (0, (scl[1] - r) / 2, 0)), r, color),
        ]
        return faces, spheres
    if shape == "sphere":
        return [], [(pos, max(scl) / 2 or 0.5, color)]
    return _box_faces(pos, scl, color), []


def _scene_geometry(spec):
    faces, spheres, lights = [], [], []
    for ent in spec.get("entities", []):
        f, s = _entity_primitives(ent)
        faces.extend(f)
        spheres.extend(s)
        if ent.get("kind") == "light":
            lights.append((tuple(float(v) for v in ent["position"]), _entity_color(ent)))
    return faces, spheres, lights


def _interpolate_camera(seq, t):
    kfs = sorted(seq["keyframes"], key=lambda k: k["t"])
    if t <= kfs[0]["t"]:
        return tuple(kfs[0]["cameraPos"]), tuple(kfs[0]["lookAt"])
    if t >= kfs[-1]["t"]:
        return tuple(kfs[-1]["cameraPos"]), tuple(kfs[-1]["lookAt"])
    for a, b in zip(kfs, kfs[1:]):
        if a["t"] <= t <= b["t"]:
            span = b["t"] - a["t"]
            u = 0.0 if span <= 0 else (t - a["t"]) / span
            pos = tuple(a["cameraPos"][i] + (b["cameraPos"][i] - a["cameraPos"][i]) * u for i in range(3))
            look = tuple(a["lookAt"][i] + (b["lookAt"][i] - a["lookAt"][i]) * u for i in range(3))
            return pos, look
    return tuple(kfs[-1]["cameraPos"]), tuple(kfs[-1]["lookAt"])


# ---------------------------------------------------------------------------
# Pure-Python raster renderer (PPM frames)
# ---------------------------------------------------------------------------


def _fill_pixel_row(buf, W, y, x0, x1, color):
    off = (y * W) * 3
    r, g, b = color
    for x in range(max(0, x0), min(W - 1, x1) + 1):
        i = off + x * 3
        buf[i] = r
        buf[i + 1] = g
        buf[i + 2] = b


def _fill_polygon(buf, W, H, pts, color):
    n = len(pts)
    if n < 3:
        return
    ys = [p[1] for p in pts]
    y0 = max(0, int(math.floor(min(ys))))
    y1 = min(H - 1, int(math.ceil(max(ys))))
    edges = [(pts[i], pts[(i + 1) % n]) for i in range(n)]
    for y in range(y0, y1 + 1):
        yc = y + 0.5
        xs = []
        for (ax, ay), (bx, by) in edges:
            if (ay <= yc < by) or (by <= yc < ay):
                xs.append(ax + (yc - ay) * (bx - ax) / (by - ay))
        xs.sort()
        for i in range(0, len(xs) - 1, 2):
            _fill_pixel_row(buf, W, y, int(math.ceil(xs[i] - 0.5)), int(math.floor(xs[i + 1] - 0.5)), color)


def _fill_circle(buf, W, H, cx, cy, r, color):
    y0 = max(0, int(cy - r))
    y1 = min(H - 1, int(cy + r))
    for y in range(y0, y1 + 1):
        dy = y + 0.5 - cy
        rr = r * r - dy * dy
        if rr <= 0:
            continue
        dx = math.sqrt(rr)
        _fill_pixel_row(buf, W, y, int(cx - dx), int(cx + dx), color)


def _shade(rgb, amount):
    return (
        max(0, min(255, int(rgb[0] * amount))),
        max(0, min(255, int(rgb[1] * amount))),
        max(0, min(255, int(rgb[2] * amount))),
    )


def render_frame(spec, w, h, cam_pos, look_at) -> bytes:
    sky = spec.get("environment", {}).get("sky", "clear-day")
    top, bottom = SKY_GRADIENTS.get(sky, SKY_GRADIENTS["clear-day"])
    buf = bytearray(w * h * 3)
    if spec.get("environment", {}).get("ocean"):
        bottom = (29, 53, 87)
    for y in range(h):
        u = y / max(1, h - 1)
        row = bytes(
            max(0, min(255, int(top[i] + (bottom[i] - top[i]) * u))) for i in range(3)
        )
        buf[y * w * 3:(y + 1) * w * 3] = row * w

    fwd = _norm(_sub(look_at, cam_pos))
    right = _norm(_cross(fwd, (0.0, 1.0, 0.0)))
    up = _cross(right, fwd)
    focal = (h / 2) / math.tan(math.radians(30))
    near = 0.05

    faces, spheres, lights = _scene_geometry(spec)
    sun_dir, sun_i = SKY_SUN.get(sky, SKY_SUN["clear-day"])

    def project(p):
        d = _sub(p, cam_pos)
        z = _dot(d, fwd)
        if z <= near:
            return None
        x = _dot(d, right)
        y = _dot(d, up)
        return (w / 2 + x * focal / z, h / 2 - y * focal / z, z)

    def light_amount(center, normal):
        amt = 0.25 + sun_i * 0.75 * max(0.0, _dot(normal, _norm(sun_dir)))
        for lp, _lc in lights:
            to_l = _sub(lp, center)
            dist = math.sqrt(_dot(to_l, to_l)) + 1e-6
            amt += 0.5 * sun_i * max(0.0, _dot(normal, _scale_v(to_l, 1 / dist))) / (1 + dist * dist / 200)
        return min(amt, 1.6)

    draw_list = []
    for pts3, rgb in faces:
        proj = [project(p) for p in pts3]
        if any(p is None for p in proj):
            continue
        centroid = _scale_v(tuple(sum(p[i] for p in pts3) for i in range(3)), 1.0 / len(pts3))
        n = _norm(_cross(_sub(pts3[1], pts3[0]), _sub(pts3[2], pts3[0])))
        if _dot(n, _sub(cam_pos, centroid)) < 0:
            n = _scale_v(n, -1)
        depth = sum(p[2] for p in proj) / len(proj)
        shaded = _shade(rgb, light_amount(centroid, n))
        draw_list.append((depth, ("poly", [(p[0], p[1]) for p in proj], shaded)))
    for center, radius, rgb in spheres:
        pr = project(center)
        if pr is None:
            continue
        rp = radius * focal / pr[2]
        if rp < 0.5:
            continue
        n = _norm(_sub(cam_pos, center))
        shaded = _shade(rgb, light_amount(center, n))
        draw_list.append((pr[2], ("circle", pr[0], pr[1], rp, shaded)))

    draw_list.sort(key=lambda item: -item[0])
    for _depth, item in draw_list:
        if item[0] == "poly":
            _fill_polygon(buf, w, h, item[1], item[2])
        else:
            _fill_circle(buf, w, h, item[1], item[2], item[3], item[4])
    return bytes(buf)


def _ppm(w, h, buf) -> bytes:
    return b"P6\n%d %d\n255\n" % (w, h) + buf


# ---------------------------------------------------------------------------
# Subcommand: validate
# ---------------------------------------------------------------------------


def cmd_validate(args) -> int:
    if args.all:
        files = [str(p) for p in _discover_all_specs()]
        if not files:
            raise ForgeError("--all: no tracks/*/specs/*.scene.json found")
    elif args.paths:
        files = list(args.paths)
    else:
        raise ForgeError("provide at least one spec path or --all")

    results = []
    for f in files:
        entry = {"path": f, "valid": False, "errors": []}
        try:
            data = _load_json(f)
            entry["errors"] = validate_spec(data, f)
            entry["valid"] = not entry["errors"]
        except ForgeError as exc:
            entry["errors"] = [str(exc)]
        results.append(entry)

    if args.json:
        print(json.dumps({"results": results}, indent=2, ensure_ascii=False))
    else:
        for r in results:
            if r["valid"]:
                print(f"OK   {r['path']}")
            else:
                for e in r["errors"]:
                    print(f"ERROR: {r['path']}: {e}", file=sys.stderr)
    return 0 if all(r["valid"] for r in results) else 1


# ---------------------------------------------------------------------------
# Subcommand: preview (offline interactive HTML)
# ---------------------------------------------------------------------------


def _embed_json(data) -> str:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _html_escape(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def build_preview_html(spec: dict) -> str:
    title = _html_escape(str(spec.get("title", spec.get("id", "scene"))))
    scene_json = _embed_json(spec)
    assertions = spec.get("playtestAssertions") or []
    assertion_rows = "".join(
        f"<li><code>{_html_escape(str(a.get('id', '?')))}</code> "
        f"[{_html_escape(str(a.get('kind', '?')))}] {_html_escape(str(a.get('description', '')))}</li>"
        for a in assertions
    )
    has_seq = "sequencer" in spec
    seq_ctrl = (
        f"<button id='play'>▶ play</button>"
        f"<input id='tl' type='range' min='0' max='{spec['sequencer']['durationSec']}' step='0.01' value='0'>"
        f"<span id='tn'>t=0.00s</span>"
        if has_seq
        else ""
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title} — forge_ctl preview</title>
<style>
html,body{{margin:0;height:100%;background:#111;color:#ddd;font:13px/1.4 monospace;overflow:hidden}}
#c{{display:block;width:100vw;height:100vh;cursor:grab}}
#ui{{position:fixed;left:8px;top:8px;background:rgba(0,0,0,.65);padding:8px 10px;border-radius:6px;max-width:46vw}}
#panel{{position:fixed;right:8px;top:8px;background:rgba(0,0,0,.65);padding:8px 10px;border-radius:6px;max-width:40vw;max-height:90vh;overflow:auto}}
#tl{{width:180px;vertical-align:middle}}
code{{color:#8ecae6}}
</style>
</head>
<body>
<canvas id="c"></canvas>
<div id="ui">
<b>{title}</b><br>
{seq_ctrl}
<div>drag: orbit &middot; wheel: zoom</div>
</div>
<div id="panel">
<b>playtestAssertions</b>
<ul>{assertion_rows or "<li>(none)</li>"}</ul>
</div>
<script>
"use strict";
const SCENE={scene_json};
const cv=document.getElementById('c'),ctx=cv.getContext('2d');
let W=innerWidth,H=innerHeight;cv.width=W;cv.height=H;
addEventListener('resize',()=>{{W=innerWidth;H=innerHeight;cv.width=W;cv.height=H;draw();}});
const SKY={{'clear-day':[[120,190,240],[205,232,248]],'sunset':[[255,140,66],[58,30,92]],'night':[[8,10,38],[32,34,74]],'overcast':[[158,160,170],[212,214,220]],'studio':[[38,38,48],[92,92,104]]}};
const SUN={{'clear-day':[0.45,0.8,0.4,1.0],'sunset':[0.8,0.25,0.5,0.9],'night':[0.2,0.3,0.9,0.35],'overcast':[0.3,0.9,0.3,0.6],'studio':[0.4,0.7,0.6,0.8]}};
const DEF={{light:[255,244,214],spawn:[56,176,0],goal:[255,214,10],poi:[0,180,216],gltf:[166,138,100]}};
function hexRGB(c,d){{if(typeof c==='string'&&/^#[0-9a-f]{{6}}$/i.test(c))return[parseInt(c.slice(1,3),16),parseInt(c.slice(3,5),16),parseInt(c.slice(5,7),16)];return d;}}
function ecolor(e){{return hexRGB(e.color,DEF[e.kind]||[170,170,180]);}}
const sub=(a,b)=>[a[0]-b[0],a[1]-b[1],a[2]-b[2]],add=(a,b)=>[a[0]+b[0],a[1]+b[1],a[2]+b[2]],mul=(a,s)=>[a[0]*s,a[1]*s,a[2]*s];
const dot=(a,b)=>a[0]*b[0]+a[1]*b[1]+a[2]*b[2];
const cross=(a,b)=>[a[1]*b[2]-a[2]*b[1],a[2]*b[0]-a[0]*b[2],a[0]*b[1]-a[1]*b[0]];
function norm(v){{const m=Math.hypot(v[0],v[1],v[2])||1;return[v[0]/m,v[1]/m,v[2]/m];}}
function boxF(p,s,col){{const[hx,hy,hz]=[s[0]/2,s[1]/2,s[2]/2];const c=[[p[0]-hx,p[1]-hy,p[2]-hz],[p[0]+hx,p[1]-hy,p[2]-hz],[p[0]+hx,p[1]+hy,p[2]-hz],[p[0]-hx,p[1]+hy,p[2]-hz],[p[0]-hx,p[1]-hy,p[2]+hz],[p[0]+hx,p[1]-hy,p[2]+hz],[p[0]+hx,p[1]+hy,p[2]+hz],[p[0]-hx,p[1]+hy,p[2]+hz]];
return[[0,1,2,3],[5,4,7,6],[4,0,3,7],[1,5,6,2],[4,5,1,0],[3,2,6,7]].map(f=>[f.map(i=>c[i]),col]);}}
function planeF(p,s,col){{const[hx,hz]=[s[0]/2,s[2]/2];return[[[[p[0]-hx,p[1],p[2]-hz],[p[0]+hx,p[1],p[2]-hz],[p[0]+hx,p[1],p[2]+hz],[p[0]-hx,p[1],p[2]+hz]],col]];}}
function prismF(p,s,col,n){{n=n||8;const rb=[],rt=[];for(let k=0;k<n;k++){{const a=2*Math.PI*k/n,x=p[0]+s[0]*Math.cos(a),z=p[2]+s[0]*Math.sin(a);rb.push([x,p[1]-s[1]/2,z]);rt.push([x,p[1]+s[1]/2,z]);}}
const f=[];for(let k=0;k<n;k++){{const k2=(k+1)%n;f.push([[rb[k],rb[k2],rt[k2],rt[k]],col]);}}f.push([rb.slice().reverse(),col]);f.push([rt,col]);return f;}}
function entityPrims(e){{const p=e.position||[0,0,0],s=e.scale||[1,1,1],col=ecolor(e),sh=e.shape,k=e.kind;
if(k==='light')return{{f:[],s:[[p,Math.max(s[0],s[1],s[2])*0.35+0.15,col]]}};
if(k==='spawn'||k==='goal'||k==='poi')return{{f:[],s:[[p,0.35,col]]}};
if(sh==='plane')return{{f:planeF(p,s,col),s:[]}};
if(sh==='cylinder')return{{f:prismF(p,s,col),s:[]}};
if(sh==='capsule'){{const r=s[0],hf=Math.max(s[1]-r,0.01)/2;return{{f:prismF(p,[s[0],Math.max(s[1]-r,0.01),s[2]],col),s:[[add(p,[0,hf,0]),r,col],[sub(p,[0,hf,0]),r,col]]}};}}
if(sh==='sphere')return{{f:[],s:[[p,Math.max(s[0],s[1],s[2])/2||0.5,col]]}};
if(k==='gltf')return{{f:boxF(p,[Math.max(s[0],1),Math.max(s[1],1),Math.max(s[2],1)],col),s:[]}};
return{{f:boxF(p,s,col),s:[]}};}}
let orbit={{theta:0.7,phi:1.1,dist:18,target:[0,1,0]}};
let dragging=false,lx=0,ly=0;
cv.addEventListener('mousedown',e=>{{dragging=true;lx=e.clientX;ly=e.clientY;cv.style.cursor='grabbing';}});
addEventListener('mouseup',()=>{{dragging=false;cv.style.cursor='grab';}});
addEventListener('mousemove',e=>{{if(!dragging)return;orbit.theta+=(e.clientX-lx)*0.005;orbit.phi=Math.max(0.05,Math.min(3.0,orbit.phi-(e.clientY-ly)*0.005));lx=e.clientX;ly=e.clientY;if(!playing)draw();}});
cv.addEventListener('wheel',e=>{{e.preventDefault();orbit.dist=Math.max(1,Math.min(200,orbit.dist*(e.deltaY>0?1.1:0.9)));if(!playing)draw();}},{{passive:false}});
let playing=false,tCur=0;
const tl=document.getElementById('tl'),btn=document.getElementById('play'),tn=document.getElementById('tn');
function kfs(){{return (SCENE.sequencer&&SCENE.sequencer.keyframes||[]).slice().sort((a,b)=>a.t-b.t);}}
function camAt(t){{const K=kfs();if(!K.length)return null;if(t<=K[0].t)return[K[0].cameraPos,K[0].lookAt];if(t>=K[K.length-1].t)return[K[K.length-1].cameraPos,K[K.length-1].lookAt];
for(let i=0;i<K.length-1;i++){{const a=K[i],b=K[i+1];if(a.t<=t&&t<=b.t){{const u=(t-a.t)/((b.t-a.t)||1);return[a.cameraPos.map((v,j)=>v+(b.cameraPos[j]-v)*u),a.lookAt.map((v,j)=>v+(b.lookAt[j]-v)*u)];}}}}
return[K[K.length-1].cameraPos,K[K.length-1].lookAt];}}
if(btn)btn.onclick=()=>{{playing=!playing;btn.textContent=playing?'⏸ pause':'▶ play';if(playing)requestAnimationFrame(tick);}};
if(tl)tl.oninput=()=>{{tCur=parseFloat(tl.value);tn.textContent='t='+tCur.toFixed(2)+'s';draw();}};
let lastTs=0;
function tick(ts){{if(!playing)return;const dt=lastTs?(ts-lastTs)/1000:0;lastTs=ts;tCur+=dt;const dur=SCENE.sequencer?SCENE.sequencer.durationSec:1;if(tCur>dur)tCur=0;if(tl)tl.value=tCur;if(tn)tn.textContent='t='+tCur.toFixed(2)+'s';draw();requestAnimationFrame(tick);}}
function draw(){{
const g=ctx.createLinearGradient(0,0,0,H);const sk=SKY[(SCENE.environment&&SCENE.environment.sky)||'clear-day']||SKY['clear-day'];
g.addColorStop(0,'rgb('+sk[0]+')');g.addColorStop(1,'rgb('+((SCENE.environment&&SCENE.environment.ocean)?'29,53,87':sk[1])+')');
ctx.fillStyle=g;ctx.fillRect(0,0,W,H);
let camPos,camLook;
if(playing||tl){{const c=camAt(tCur);if(c){{camPos=c[0];camLook=c[1];}}}}
if(!camPos){{const t=orbit.target,d=orbit.dist;camPos=[t[0]+d*Math.sin(orbit.phi)*Math.sin(orbit.theta),t[1]+d*Math.cos(orbit.phi),t[2]+d*Math.sin(orbit.phi)*Math.cos(orbit.theta)];camLook=t;}}
const fwd=norm(sub(camLook,camPos)),right=norm(cross(fwd,[0,1,0])),up=cross(right,fwd);
const focal=(H/2)/Math.tan(Math.PI/6),near=0.05;
const sun=(SUN[(SCENE.environment&&SCENE.environment.sky)||'clear-day']||SUN['clear-day']);
const lights=(SCENE.entities||[]).filter(e=>e.kind==='light').map(e=>[e.position,ecolor(e)]);
function proj(p){{const d=sub(p,camPos),z=dot(d,fwd);if(z<=near)return null;return[W/2+dot(d,right)*focal/z,H/2-dot(d,up)*focal/z,z];}}
function lam(c,n){{let a=0.25+sun[3]*0.75*Math.max(0,dot(n,norm(sun)));for(const[lp]of lights){{const tl2=sub(lp,c),dist=Math.hypot(tl2[0],tl2[1],tl2[2])+1e-6;a+=0.5*sun[3]*Math.max(0,dot(n,mul(tl2,1/dist)))/(1+dist*dist/200);}}return Math.min(a,1.6);}}
const items=[];
for(const e of(SCENE.entities||[])){{const pr=entityPrims(e);
for(const[pts,col]of pr.f){{const pj=pts.map(proj);if(pj.some(p=>!p))continue;
const cen=mul(pts.reduce((a,p)=>[a[0]+p[0]/pts.length,a[1]+p[1]/pts.length,a[2]+p[2]/pts.length],[0,0,0]),1);
let n=norm(cross(sub(pts[1],pts[0]),sub(pts[2],pts[0])));if(dot(n,sub(camPos,cen))<0)n=mul(n,-1);
const dep=pj.reduce((a,p)=>a+p[2],0)/pj.length;const sh=lam(cen,n);
items.push({{d:dep,fn:()=>{{ctx.beginPath();ctx.moveTo(pj[0][0],pj[0][1]);for(let i=1;i<pj.length;i++)ctx.lineTo(pj[i][0],pj[i][1]);ctx.closePath();ctx.fillStyle='rgb('+col.map(v=>Math.max(0,Math.min(255,v*sh|0))).join(',')+')';ctx.fill();}}}});}}
for(const[c,r,col]of pr.s){{const p=proj(c);if(!p)continue;const rp=r*focal/p[2];if(rp<0.5)continue;const sh=lam(c,norm(sub(camPos,c)));
items.push({{d:p[2],fn:()=>{{ctx.beginPath();ctx.arc(p[0],p[1],rp,0,7);ctx.fillStyle='rgb('+col.map(v=>Math.max(0,Math.min(255,v*sh|0))).join(',')+')';ctx.fill();}}}});}}}}
for(const e of(SCENE.entities||[])){{if(e.kind!=='poi')continue;const p=proj(e.position||[0,0,0]);if(!p)continue;
items.push({{d:p[2]-0.01,fn:()=>{{ctx.beginPath();ctx.arc(p[0],p[1],6,0,7);ctx.strokeStyle='#00b4d8';ctx.lineWidth=2;ctx.stroke();ctx.fillStyle='#fff';ctx.font='12px monospace';ctx.fillText(e.name,p[0]+9,p[1]+4);}}}});}}
items.sort((a,b)=>b.d-a.d);for(const it of items)it.fn();
}}
draw();
</script>
</body>
</html>
"""


def cmd_preview(args) -> int:
    data = _load_json(args.spec)
    errors = validate_spec(data, args.spec)
    if errors:
        raise ForgeError("spec validation failed:\n  - " + "\n  - ".join(errors))
    html = build_preview_html(data)
    out = _resolve_write_target(args.out)
    _atomic_write(out, html.encode("utf-8"))
    print(f"OK preview written: {out}")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: render-preview (PPM frames -> ffmpeg H.264 MP4)
# ---------------------------------------------------------------------------


def _parse_resolution(res: str):
    m = re.match(r"^(\d+)[xX](\d+)$", res.strip())
    if not m:
        raise ForgeError(f"invalid resolution {res!r} (expected WxH)")
    return int(m.group(1)), int(m.group(2))


def _strict_scale(raw: str) -> str:
    """Strict ASCII integer (or WxH) --scale parsing; never leaks ValueError."""
    m = re.fullmatch(r"[0-9]{1,5}", raw, re.ASCII)
    if m:
        val = int(m.group())
        if not (16 <= val <= 1920):
            raise ForgeError("invalid --scale: expected W (16..1920) or WxH (16..1920 each)")
        return m.group()
    m = re.fullmatch(r"([0-9]{1,5})[xX]([0-9]{1,5})", raw, re.ASCII)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        if 16 <= w <= 1920 and 16 <= h <= 1920:
            return f"{w}x{h}"
    raise ForgeError("invalid --scale: expected W (16..1920) or WxH (16..1920 each)")


def _strict_max_frames(raw: str) -> int:
    """Strict ASCII integer --max-frames parsing; never leaks ValueError."""
    m = re.fullmatch(r"[0-9]{1,5}", raw, re.ASCII)
    if m:
        val = int(m.group())
        if 1 <= val <= 3600:
            return val
    raise ForgeError("invalid --max-frames: expected integer in 1..3600")


def _fit_scale(w, h, scale: str):
    s = scale.strip()
    if "x" in s.lower():
        sw, sh = _parse_resolution(s)
    else:
        sw = int(s)
        if sw <= 0:
            raise ForgeError(f"--scale width must be positive (got {s!r})")
        sh = max(2, int(round(sw * h / w)))
    return max(2, sw - sw % 2), max(2, sh - sh % 2)


def cmd_render(args) -> int:
    data = _load_json(args.spec)
    errors = validate_spec(data, args.spec)
    if errors:
        raise ForgeError("spec validation failed:\n  - " + "\n  - ".join(errors))
    seq = data.get("sequencer")
    if not seq:
        raise ForgeError(f"{args.spec}: sequencer is required for render-preview")

    fps = int(seq["fps"])
    duration = float(seq["durationSec"])
    n_frames = max(2, int(round(duration * fps)))
    if args.max_frames is not None:
        n_frames = min(n_frames, _strict_max_frames(args.max_frames))

    base_w, base_h = _parse_resolution(seq.get("resolution", "1920x1080"))
    if args.scale:
        w, h = _fit_scale(base_w, base_h, _strict_scale(args.scale))
    elif base_h > base_w:
        # portrait default: cap height at 480, keep aspect (1080x1920 -> 270x480)
        h = 480
        w = max(2, int(round(480 * base_w / base_h)))
    else:
        w = 480
        h = max(2, int(round(480 * base_h / base_w)))
    w -= w % 2
    h -= h % 2

    out_abs = _resolve_write_target(args.out)
    if not out_abs.is_absolute():
        out_abs = Path(os.getcwd()) / out_abs
    orig_mode = _require_regular_target(out_abs)
    out_abs.parent.mkdir(parents=True, exist_ok=True)

    ffmpeg = shutil.which("ffmpeg")
    tmp_mp4 = out_abs.parent / f"{out_abs.name}.tmp{os.getpid()}.mp4"
    cmd = [
        ffmpeg or "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-framerate",
        str(fps),
        "-i",
        "frame_%05d.ppm",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        "23",
        str(tmp_mp4),
    ]

    if args.dry_run:
        plan = {
            "frames": n_frames,
            "fps": fps,
            "resolution": [w, h],
            "durationSec": duration,
            "output": str(out_abs),
            "ffmpeg": cmd,
        }
        print(json.dumps(plan, indent=2))
        return 0

    if ffmpeg is None:
        raise ForgeError("ffmpeg not found on PATH (required for render-preview)")

    with tempfile.TemporaryDirectory(prefix="forge_ctl_") as tmpdir:
        for i in range(n_frames):
            t = duration * i / n_frames
            cam_pos, look_at = _interpolate_camera(seq, t)
            buf = render_frame(data, w, h, cam_pos, look_at)
            (Path(tmpdir) / f"frame_{i:05d}.ppm").write_bytes(_ppm(w, h, buf))
        proc = subprocess.run(
            cmd,
            cwd=tmpdir,
            capture_output=True,
            timeout=600,
        )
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
        raise ForgeError(f"render produced empty output: {out_abs} (0 bytes)")
    print(f"OK rendered {n_frames} frames -> {out_abs} ({size} bytes)")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: compile-talos-stub (deterministic IR + TS scaffold)
# ---------------------------------------------------------------------------


def _fmt_num(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    return repr(float(v))


def _fmt_vec(v) -> str:
    return "[" + ", ".join(_fmt_num(x) for x in v) + "]"


def build_talos_ir(spec: dict) -> str:
    lines = []
    lines.append("# .talos IR — talos-forge-lab Phase 0 deterministic stub")
    lines.append(f"# scene {spec['id']} (track {spec['track']}) — replaced by Talos Engine compiler in Phase 1")
    lines.append(f"scene \"{spec['id']}\" {{")
    lines.append(f"  track \"{spec['track']}\"")
    lines.append(f"  title \"{spec['title']}\"")
    env = spec.get("environment", {})
    lines.append(f"  sky \"{env.get('sky', 'clear-day')}\"")
    lines.append(f"  weather \"{env.get('weather', 'none')}\"")
    lines.append(f"  gravity {_fmt_num(env.get('gravity', -9.81))}")
    lines.append(f"  ocean {_fmt_num(bool(env.get('ocean', False)))}")
    lines.append("}")
    for ent in spec.get("entities", []):
        lines.append("")
        lines.append(f"entity \"{ent['name']}\" {{")
        lines.append(f"  kind \"{ent['kind']}\"")
        if "shape" in ent:
            lines.append(f"  shape \"{ent['shape']}\"")
        if "assetPath" in ent:
            lines.append(f"  asset \"{ent['assetPath']}\"")
        lines.append(f"  position {_fmt_vec(ent['position'])}")
        if "rotationDeg" in ent:
            lines.append(f"  rotationDeg {_fmt_vec(ent['rotationDeg'])}")
        if "scale" in ent:
            lines.append(f"  scale {_fmt_vec(ent['scale'])}")
        if "color" in ent:
            lines.append(f"  color \"{ent['color']}\"")
        if "physics" in ent:
            lines.append(f"  physics \"{ent['physics']}\"")
        if "tags" in ent:
            lines.append(f"  tags [{', '.join('\"' + t + '\"' for t in ent['tags'])}]")
        lines.append("}")
    seq = spec.get("sequencer")
    if seq:
        lines.append("")
        lines.append("sequencer {")
        lines.append(f"  duration {_fmt_num(seq['durationSec'])}")
        lines.append(f"  fps {_fmt_num(seq['fps'])}")
        if "resolution" in seq:
            lines.append(f"  resolution \"{seq['resolution']}\"")
        for kf in sorted(seq["keyframes"], key=lambda k: k["t"]):
            lines.append(
                f"  keyframe {{ t {_fmt_num(kf['t'])} camera {_fmt_vec(kf['cameraPos'])} lookAt {_fmt_vec(kf['lookAt'])} }}"
            )
        lines.append("}")
    for a in spec.get("playtestAssertions", []):
        lines.append("")
        lines.append(f"assertion \"{a['id']}\" {{")
        lines.append(f"  kind \"{a['kind']}\"")
        if "timeoutSec" in a:
            lines.append(f"  timeout {_fmt_num(a['timeoutSec'])}")
        lines.append(f"  description \"{a['description']}\"")
        lines.append("}")
    lines.append("")
    return "\n".join(lines)


def build_ts_scaffold(spec: dict) -> str:
    entities_literal = json.dumps(
        spec.get("entities", []), ensure_ascii=False, indent=2, sort_keys=True
    )
    seq_literal = (
        json.dumps(spec["sequencer"], ensure_ascii=False, indent=2, sort_keys=True)
        if "sequencer" in spec
        else "null"
    )
    return f"""// Generated by forge_ctl compile-talos-stub — deterministic Phase 0 scaffold.
// Replace with the real Talos Engine TypeScript bindings once the early-access
// key lands (docs/talos-access-checklist.md).

import type {{ TalosScene, TalosEntity, TalosSequencer }} from "@talos/engine"; // Phase 1 placeholder

export const SCENE_ID = "{spec['id']}";
export const TRACK = "{spec['track']}";
export const TITLE = {json.dumps(spec['title'], ensure_ascii=False)};

export const ENTITIES: TalosEntity[] = {entities_literal};

export const SEQUENCER: TalosSequencer | null = {seq_literal};

export function buildScene(): TalosScene {{
  return {{
    version: "{spec['version']}",
    id: SCENE_ID,
    track: TRACK,
    title: TITLE,
    environment: {json.dumps(spec.get("environment", {}), ensure_ascii=False, sort_keys=True)},
    entities: ENTITIES,
    sequencer: SEQUENCER,
  }};
}}
"""


def cmd_compile(args) -> int:
    data = _load_json(args.spec)
    errors = validate_spec(data, args.spec)
    if errors:
        raise ForgeError("spec validation failed:\n  - " + "\n  - ".join(errors))
    ir_text = build_talos_ir(data)
    ts_text = build_ts_scaffold(data)
    raw = Path(_expanduser_strict(args.out, "--out"))
    out = _resolve_write_target(args.out)
    # Mode is decided by the ORIGINAL --out suffix (pre-resolve), so a
    # suffix-less symlink pointing at a plain file still means single-file mode.
    if out.is_dir():
        directory_mode = True
    elif raw.suffix != "":
        directory_mode = False
    elif raw.is_symlink() and out.exists():
        directory_mode = False
    else:
        if out.exists():
            raise ForgeError("output path exists and is not a directory")
        directory_mode = True
    if directory_mode:
        # Resolve each derived path so inner symlinks survive os.replace.
        talos_path = _resolve_write_target(str(out / f"{data['id']}.talos"))
        ts_path = _resolve_write_target(str(out / f"{data['id']}.controller.ts"))
    else:
        talos_path = out
        ts_path = _resolve_write_target(str(out.with_name(out.stem + ".controller.ts")))
    _atomic_write(talos_path, ir_text.encode("utf-8"))
    _atomic_write(ts_path, ts_text.encode("utf-8"))
    print(f"OK talos stub written: {talos_path}, {ts_path}")
    return 0


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = _SafeArgumentParser(
        prog="forge_ctl",
        description="Talos Forge Lab Phase 0 engine-agnostic scene CLI (stdlib + ffmpeg only).",
    )
    sub = p.add_subparsers(dest="command", required=True)

    pv = sub.add_parser("validate", help="Validate scene spec files against scene-spec.schema.json")
    pv.add_argument("paths", nargs="*", help="scene spec JSON files")
    pv.add_argument("--all", action="store_true", help="validate tracks/*/specs/*.scene.json")
    pv.add_argument("--json", action="store_true", help="emit a JSON report")
    pv.set_defaults(func=cmd_validate)

    pp = sub.add_parser("preview", help="Generate an offline interactive HTML 3D previewer")
    pp.add_argument("spec", help="scene spec JSON file")
    pp.add_argument("--out", required=True, help="output .html path")
    pp.set_defaults(func=cmd_preview)

    rp = sub.add_parser("render-preview", help="Render sequencer keyframes to an H.264 MP4 via ffmpeg")
    rp.add_argument("spec", help="scene spec JSON file (sequencer required)")
    rp.add_argument("--out", required=True, help="output .mp4 path")
    rp.add_argument("--scale", default=None, help="output width 16..1920 (aspect kept), e.g. 480 -> 480x852 for 1080x1920; or WxH like 640x360")
    rp.add_argument("--max-frames", default=None, help="cap the frame count, integer 1..3600")
    rp.add_argument("--dry-run", action="store_true", help="print the JSON render plan without writing files")
    rp.set_defaults(func=cmd_render)

    cp = sub.add_parser("compile-talos-stub", help="Compile a deterministic .talos IR + TypeScript scaffold")
    cp.add_argument("spec", help="scene spec JSON file")
    cp.add_argument("--out", required=True, help="output directory or .talos file path")
    cp.set_defaults(func=cmd_compile)
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ForgeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except MemoryError:
        print("ERROR: out of memory", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"ERROR: I/O error ({exc.strerror or 'operation failed'})", file=sys.stderr)
        return 1
    except (ValueError, RecursionError, UnicodeEncodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())