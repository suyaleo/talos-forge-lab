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
    if kind == "camera":
        # Camera entities are viewpoint markers (drawn as HUD rings in the
        # previewer); an opaque solid box here would block the camera view.
        return [], []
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
# Phase 0.5: camera interpolation, rotation-aware geometry, render extras
# ---------------------------------------------------------------------------


def _cam_interp(seq, t, mode: str = "linear"):
    """Camera state at time t. mode 'linear': piecewise linear; 'smooth':
    Catmull-Rom through keyframes (position + lookAt), clamped at the ends."""
    kfs = sorted(seq["keyframes"], key=lambda k: k["t"])
    n = len(kfs)
    if n == 0:
        raise ForgeError("sequencer.keyframes: no keyframes")
    if t <= kfs[0]["t"]:
        return tuple(kfs[0]["cameraPos"]), tuple(kfs[0]["lookAt"])
    if t >= kfs[-1]["t"]:
        return tuple(kfs[-1]["cameraPos"]), tuple(kfs[-1]["lookAt"])
    if mode == "linear" or n < 3:
        for a, b in zip(kfs, kfs[1:]):
            if a["t"] <= t <= b["t"]:
                span = b["t"] - a["t"]
                u = 0.0 if span <= 0 else (t - a["t"]) / span
                pos = tuple(
                    a["cameraPos"][i] + (b["cameraPos"][i] - a["cameraPos"][i]) * u
                    for i in range(3)
                )
                look = tuple(
                    a["lookAt"][i] + (b["lookAt"][i] - a["lookAt"][i]) * u
                    for i in range(3)
                )
                return pos, look
        return tuple(kfs[-1]["cameraPos"]), tuple(kfs[-1]["lookAt"])
    # Catmull-Rom: find segment [k1, k2], duplicate end neighbors.
    idx = 0
    for i in range(n - 1):
        if kfs[i]["t"] <= t <= kfs[i + 1]["t"]:
            idx = i
            break
    p0 = kfs[max(idx - 1, 0)]
    p1 = kfs[idx]
    p2 = kfs[min(idx + 1, n - 1)]
    p3 = kfs[min(idx + 2, n - 1)]
    span = p2["t"] - p1["t"]
    u = 0.0 if span <= 0 else (t - p1["t"]) / span

    def cr(v0, v1, v2, v3):
        return (
            0.5
            * (
                2 * v1
                + (v2 - v0) * u
                + (2 * v0 - 5 * v1 + 4 * v2 - v3) * u * u
                + (3 * v1 - v0 - 3 * v2 + v3) * u * u * u
            )
        )

    pos = tuple(cr(p0["cameraPos"][i], p1["cameraPos"][i], p2["cameraPos"][i], p3["cameraPos"][i]) for i in range(3))
    look = tuple(cr(p0["lookAt"][i], p1["lookAt"][i], p2["lookAt"][i], p3["lookAt"][i]) for i in range(3))
    return pos, look


# Backwards-compatible alias used by Phase 0 callers.
def _interpolate_camera(seq, t, mode: str = "linear"):
    return _cam_interp(seq, t, mode)


def _rot_euler(deg):
    """Euler XYZ rotation matrix as three basis vectors (right, up, forward)."""
    rx, ry, rz = (math.radians(float(v)) for v in deg)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    # R = Rz * Ry * Rx (rows), columns are the rotated basis vectors.
    m00 = cz * cy
    m01 = cz * sy * sx - sz * cx
    m02 = cz * sy * cx + sz * sx
    m10 = sz * cy
    m11 = sz * sy * sx + cz * cx
    m12 = sz * sy * cx - cz * sx
    m20 = -sy
    m21 = cy * sx
    m22 = cy * cx
    right = (m00, m01, m02)
    up = (m10, m11, m12)
    fwd = (m20, m21, m22)
    return right, up, fwd


def _rotate_points(pts, pos, deg):
    if not deg:
        return pts
    right, up, fwd = _rot_euler(deg)
    px, py, pz = pos
    out = []
    for x, y, z in pts:
        lx, ly, lz = x - px, y - py, z - pz
        out.append(
            (
                px + lx * right[0] + ly * right[1] + lz * right[2],
                py + lx * up[0] + ly * up[1] + lz * up[2],
                pz + lx * fwd[0] + ly * fwd[1] + lz * fwd[2],
            )
        )
    return out


def _entity_primitives_r(spec, ent):
    """_entity_primitives with Euler XYZ rotationDeg applied about position."""
    faces, spheres = _entity_primitives(ent)
    rot = ent.get("rotationDeg")
    if not rot:
        return faces, spheres
    pos = tuple(float(v) for v in ent.get("position", [0, 0, 0]))
    faces = [(_rotate_points(pts, pos, rot), col) for pts, col in faces]
    spheres = [
        (_rotate_points([center], pos, rot)[0], r, col) for center, r, col in spheres
    ]
    return faces, spheres


def _scene_geometry_r(spec):
    faces, spheres, lights = [], [], []
    for ent in spec.get("entities", []):
        f, s = _entity_primitives_r(spec, ent)
        faces.extend(f)
        spheres.extend(s)
        if ent.get("kind") == "light":
            lights.append((tuple(float(v) for v in ent["position"]), _entity_color(ent)))
    return faces, spheres, lights


WEATHER_TINT = {
    "fog": ((0.72, 0.75, 0.78), 0.38),
    "rain": ((0.42, 0.47, 0.56), 0.24),
    "snow": ((0.85, 0.88, 0.94), 0.20),
}


def _blend_tint(rgb, tint, amt):
    return (
        max(0, min(255, int(rgb[0] * (1 - amt) + tint[0] * 255 * amt))),
        max(0, min(255, int(rgb[1] * (1 - amt) + tint[1] * 255 * amt))),
        max(0, min(255, int(rgb[2] * (1 - amt) + tint[2] * 255 * amt))),
    )


def _grid_faces(spec):
    """Subtle ground grid: thin quads on the y=0 plane within +/-12 units."""
    color = (105, 112, 122)
    faces = []
    half = 12.0
    step = 2.0
    wdt = 0.03
    for k in range(-6, 7):
        c = k * step
        faces.append(([(c - wdt, 0.002, -half), (c + wdt, 0.002, -half), (c + wdt, 0.002, half), (c - wdt, 0.002, half)], color))
        faces.append(([(-half, 0.002, c - wdt), (half, 0.002, c - wdt), (half, 0.002, c + wdt), (-half, 0.002, c + wdt)], color))
    return faces


def render_frame(spec, w, h, cam_pos, look_at) -> bytes:
    sky = spec.get("environment", {}).get("sky", "clear-day")
    weather = spec.get("environment", {}).get("weather", "none")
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

    faces, spheres, lights = _scene_geometry_r(spec)
    faces.extend(_grid_faces(spec))
    sun_dir, sun_i = SKY_SUN.get(sky, SKY_SUN["clear-day"])
    weather_tint = WEATHER_TINT.get(weather)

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
        if weather_tint:
            shaded = _blend_tint(shaded, weather_tint[0], weather_tint[1])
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
        if weather_tint:
            shaded = _blend_tint(shaded, weather_tint[0], weather_tint[1])
        draw_list.append((pr[2], ("circle", pr[0], pr[1], rp, shaded)))

    draw_list.sort(key=lambda item: -item[0])
    for _depth, item in draw_list:
        if item[0] == "poly":
            _fill_polygon(buf, w, h, item[1], item[2])
        else:
            _fill_circle(buf, w, h, item[1], item[2], item[3], item[4])
    return bytes(buf)


# ---------------------------------------------------------------------------
# 5x7 bitmap HUD (pure Python, no fontconfig / drawtext injection surface)
# ---------------------------------------------------------------------------

HUD_FONT_5X7 = {
    "0": (".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."),
    "1": ("..#..", ".##..", "..#..", "..#..", "..#..", "..#..", ".###."),
    "2": (".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"),
    "3": ("#####", "...#.", "..#..", "...#.", "....#", "#...#", ".###."),
    "4": ("...##", "..#.#", ".#..#", "#...#", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "#....", "####.", "....#", "#...#", ".###."),
    "6": ("..##.", ".#...", "#....", "####.", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "...#.", ".##.."),
    "A": (".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "B": ("####.", "#...#", "#...#", "####.", "#...#", "#...#", "####."),
    "C": (".###.", "#...#", "#....", "#....", "#....", "#...#", ".###."),
    "D": ("####.", "#...#", "#...#", "#...#", "#...#", "#...#", "####."),
    "E": ("#####", "#....", "#....", "####.", "#....", "#....", "#####"),
    "F": ("#####", "#....", "#....", "####.", "#....", "#....", "#...."),
    "G": (".###.", "#...#", "#....", "#..##", "#...#", "#...#", ".###."),
    "H": ("#...#", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "I": (".###.", "..#..", "..#..", "..#..", "..#..", "..#..", ".###."),
    "J": ("..###", "...#.", "...#.", "...#.", "...#.", "#..#.", ".##.."),
    "K": ("#...#", "#..#.", "#.#..", "##...", "#.#..", "#..#.", "#...#"),
    "L": ("#....", "#....", "#....", "#....", "#....", "#....", "#####"),
    "M": ("#...#", "##.##", "#.#.#", "#.#.#", "#...#", "#...#", "#...#"),
    "N": ("#...#", "##..#", "#.#.#", "#..##", "#...#", "#...#", "#...#"),
    "O": (".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "P": ("####.", "#...#", "#...#", "####.", "#....", "#....", "#...."),
    "Q": (".###.", "#...#", "#...#", "#...#", "#.#.#", "#..#.", ".##.#"),
    "R": ("####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"),
    "S": (".####", "#....", "#....", ".###.", "....#", "....#", "####."),
    "T": ("#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."),
    "U": ("#...#", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "V": ("#...#", "#...#", "#...#", "#...#", "#...#", ".#.#.", "..#.."),
    "W": ("#...#", "#...#", "#...#", "#.#.#", "#.#.#", "##.##", "#...#"),
    "X": ("#...#", "#...#", ".#.#.", "..#..", ".#.#.", "#...#", "#...#"),
    "Y": ("#...#", "#...#", ".#.#.", "..#..", "..#..", "..#..", "..#.."),
    "Z": ("#####", "....#", "...#.", "..#..", ".#...", "#....", "#####"),
    " ": (".....", ".....", ".....", ".....", ".....", ".....", "....."),
    "-": (".....", ".....", ".....", "#####", ".....", ".....", "....."),
    "_": (".....", ".....", ".....", ".....", ".....", ".....", "#####"),
    ".": (".....", ".....", ".....", ".....", ".....", ".##..", ".##.."),
    ":": (".....", ".##..", ".##..", ".....", ".##..", ".##..", "....."),
    "/": ("....#", "....#", "...#.", "..#..", ".#...", "#....", "#...."),
    "|": ("..#..", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."),
}


def _hud_glyph(ch: str) -> tuple:
    """7 rows of 5 '#'/'.' chars; unknown chars render as '-'."""
    return HUD_FONT_5X7.get(ch.upper(), HUD_FONT_5X7["-"])


def draw_hud(buf, w, h, lines) -> None:
    """Burn a crisp 5x7 bitmap HUD (scaled 2x) as bright white glyphs on a
    dark translucent-looking banner across the top of an RGB buffer."""
    scale = 2 if h >= 240 else 1
    cw, chh = 5 * scale + scale, 7 * scale + scale  # cell + 1px gap
    pad = 4 * scale
    banner_h = min(h, pad + len(lines) * chh + pad)
    for y in range(banner_h):
        off = y * w * 3
        for x in range(w):
            i = off + x * 3
            buf[i] = 18
            buf[i + 1] = 22
            buf[i + 2] = 30
    for li, line in enumerate(lines):
        x0 = pad
        y0 = pad + li * chh
        for ci, ch in enumerate(line):
            glyph = _hud_glyph(ch)
            for gy in range(7):
                row = glyph[gy]
                for gx in range(5):
                    if row[gx] != "#":
                        continue
                    px = x0 + ci * cw + gx * scale
                    py = y0 + gy * scale
                    for sy in range(scale):
                        for sx in range(scale):
                            xx, yy = px + sx, py + sy
                            if 0 <= xx < w and 0 <= yy < h:
                                i = (yy * w + xx) * 3
                                buf[i] = 245
                                buf[i + 1] = 245
                                buf[i + 2] = 245


def _timecode(n_frames: int, fps: int) -> str:
    total = n_frames / max(1, fps)
    mm = int(total // 60)
    ss = int(total % 60)
    ff = int((total - int(total)) * fps)
    return f"{mm:02d}:{ss:02d}.{ff:02d}"


def hud_lines_for(spec, frame_i: int, n_frames: int, fps: int) -> list:
    sid = str(spec.get("id", "?"))[:24]
    track = str(spec.get("track", "?"))[:20]
    return [
        f"SCENE {sid}",
        f"TRACK {track}",
        f"FRAME {frame_i + 1}/{n_frames} TC {_timecode(frame_i, fps)}",
    ]


# ---------------------------------------------------------------------------
# Strict flag parsers (Phase 0.5)
# ---------------------------------------------------------------------------


def _strict_ascii_int(raw: str, what: str, lo: int, hi: int) -> int:
    m = re.fullmatch(r"[0-9]{1,5}", raw, re.ASCII)
    if not m:
        raise ForgeError(f"invalid {what}: expected integer in {lo}..{hi}")
    val = int(m.group())
    if not (lo <= val <= hi):
        raise ForgeError(f"invalid {what}: expected integer in {lo}..{hi} (got {val})")
    return val


def _strict_choice(raw: str, what: str, choices) -> str:
    if raw not in choices:
        raise ForgeError(f"invalid {what}: expected one of {list(choices)} (got {_sanitize_echo(raw, 40)!r})")
    return raw


def _resolve_optional_out(raw: str, what: str) -> Path:
    """Resolve a Phase 0.5 output path: surrogate/unknown-user safe, absolute."""
    out = _resolve_write_target(raw)
    out = Path(_expanduser_strict(raw, what))
    out = out if out.is_absolute() else Path(os.getcwd()) / out
    return out


def _import_sibling(module_name: str):
    """Local stdlib-only import of a sibling module under scripts/, cwd-independent.

    forge_ctl is pre-registered in sys.modules so the sibling's `from
    forge_ctl import ...` reuses this exact module object — otherwise the
    sibling would get a second class hierarchy whose ForgeError would escape
    main()'s handler and leak a traceback.
    """
    import importlib.util

    sys.modules.setdefault("forge_ctl", sys.modules[__name__])
    path = Path(__file__).resolve().parent / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ForgeError(f"cannot load helper module {module_name}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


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


PREVIEW_JS = r"""const cv=document.getElementById('c'),ctx=cv.getContext('2d');
let W=innerWidth,H=innerHeight;cv.width=W;cv.height=H;
addEventListener('resize',()=>{W=innerWidth;H=innerHeight;cv.width=W;cv.height=H;draw();});
const SKY={'clear-day':[[120,190,240],[205,232,248]],'sunset':[[255,140,66],[58,30,92]],'night':[[8,10,38],[32,34,74]],'overcast':[[158,160,170],[212,214,220]],'studio':[[38,38,48],[92,92,104]]};
const SUN={'clear-day':[0.45,0.8,0.4,1.0],'sunset':[0.8,0.25,0.5,0.9],'night':[0.2,0.3,0.9,0.35],'overcast':[0.3,0.9,0.3,0.6],'studio':[0.4,0.7,0.6,0.8]};
const DEF={light:[255,244,214],spawn:[56,176,0],goal:[255,214,10],poi:[0,180,216],gltf:[166,138,100]};
const TINT={fog:[[0.72,0.75,0.78],0.38],rain:[[0.42,0.47,0.56],0.24],snow:[[0.85,0.88,0.94],0.20]};
function hexRGB(c,d){if(typeof c==='string'&&/^#[0-9a-f]{6}$/i.test(c))return[parseInt(c.slice(1,3),16),parseInt(c.slice(3,5),16),parseInt(c.slice(5,7),16)];return d;}
function ecolor(e){return hexRGB(e.color,DEF[e.kind]||[170,170,180]);}
const sub=(a,b)=>[a[0]-b[0],a[1]-b[1],a[2]-b[2]],add=(a,b)=>[a[0]+b[0],a[1]+b[1],a[2]+b[2]],mul=(a,s)=>[a[0]*s,a[1]*s,a[2]*s];
const dot=(a,b)=>a[0]*b[0]+a[1]*b[1]+a[2]*b[2];
const cross=(a,b)=>[a[1]*b[2]-a[2]*b[1],a[2]*b[0]-a[0]*b[2],a[0]*b[1]-a[1]*b[0]];
function norm(v){const m=Math.hypot(v[0],v[1],v[2])||1;return[v[0]/m,v[1]/m,v[2]/m];}
function rotMat(deg){if(!deg)return null;const rx=deg[0]*Math.PI/180,ry=deg[1]*Math.PI/180,rz=deg[2]*Math.PI/180;
const cx=Math.cos(rx),sx=Math.sin(rx),cy=Math.cos(ry),sy=Math.sin(ry),cz=Math.cos(rz),sz=Math.sin(rz);
return[[cz*cy,cz*sy*sx-sz*cx,cz*sy*cx+sz*sx],[sz*cy,sz*sy*sx+cz*cx,sz*sy*cx-cz*sx],[-sy,cy*sx,cy*cx]];}
function rotPt(p,pos,m){if(!m)return p;const l=[p[0]-pos[0],p[1]-pos[1],p[2]-pos[2]];
return[pos[0]+l[0]*m[0][0]+l[1]*m[0][1]+l[2]*m[0][2],pos[1]+l[0]*m[1][0]+l[1]*m[1][1]+l[2]*m[1][2],pos[2]+l[0]*m[2][0]+l[1]*m[2][1]+l[2]*m[2][2]];}
function rotAll(prims,pos){const m=rotMat(prims.rot);if(!m)return prims;
return{f:prims.f.map(([pts,col])=>[pts.map(p=>rotPt(p,pos,m)),col]),s:prims.s.map(([c,r,col])=>[rotPt(c,pos,m),r,col]),rot:m};}
function boxF(p,s,col){const[hx,hy,hz]=[s[0]/2,s[1]/2,s[2]/2];const c=[[p[0]-hx,p[1]-hy,p[2]-hz],[p[0]+hx,p[1]-hy,p[2]-hz],[p[0]+hx,p[1]+hy,p[2]-hz],[p[0]-hx,p[1]+hy,p[2]-hz],[p[0]-hx,p[1]-hy,p[2]+hz],[p[0]+hx,p[1]-hy,p[2]+hz],[p[0]+hx,p[1]+hy,p[2]+hz],[p[0]-hx,p[1]+hy,p[2]+hz]];
return[[0,1,2,3],[5,4,7,6],[4,0,3,7],[1,5,6,2],[4,5,1,0],[3,2,6,7]].map(f=>[f.map(i=>c[i]),col]);}
function planeF(p,s,col){const[hx,hz]=[s[0]/2,s[2]/2];return[[[[p[0]-hx,p[1],p[2]-hz],[p[0]+hx,p[1],p[2]-hz],[p[0]+hx,p[1],p[2]+hz],[p[0]-hx,p[1],p[2]+hz]],col]];}
function prismF(p,s,col,n){n=n||8;const rb=[],rt=[];for(let k=0;k<n;k++){const a=2*Math.PI*k/n,x=p[0]+s[0]*Math.cos(a),z=p[2]+s[0]*Math.sin(a);rb.push([x,p[1]-s[1]/2,z]);rt.push([x,p[1]+s[1]/2,z]);}
const f=[];for(let k=0;k<n;k++){const k2=(k+1)%n;f.push([[rb[k],rb[k2],rt[k2],rt[k]],col]);}f.push([rb.slice().reverse(),col]);f.push([rt,col]);return f;}
function entityPrims(e){const p=e.position||[0,0,0],s=e.scale||[1,1,1],col=ecolor(e),sh=e.shape,k=e.kind;
let r;
if(k==='camera')r={f:[],s:[]};
else if(k==='light')r={f:[],s:[[p,Math.max(s[0],s[1],s[2])*0.35+0.15,col]]};
else if(k==='spawn'||k==='goal'||k==='poi')r={f:[],s:[[p,0.35,col]]};
else if(sh==='plane')r={f:planeF(p,s,col),s:[]};
else if(sh==='cylinder')r={f:prismF(p,s,col),s:[]};
else if(sh==='capsule'){const rr=s[0],hf=Math.max(s[1]-rr,0.01)/2;r={f:prismF(p,[s[0],Math.max(s[1]-rr,0.01),s[2]],col),s:[[add(p,[0,hf,0]),rr,col],[sub(p,[0,hf,0]),rr,col]]};}
else if(sh==='sphere')r={f:[],s:[[p,Math.max(s[0],s[1],s[2])/2||0.5,col]]};
else if(k==='gltf')r={f:boxF(p,[Math.max(s[0],1),Math.max(s[1],1),Math.max(s[2],1)],col),s:[]};
else r={f:boxF(p,s,col),s:[]};
r.rot=e.rotationDeg||null;
return rotAll(r,p);}
let orbit={theta:0.7,phi:1.1,dist:18,target:[0,1,0]};
let camMode=SCENE.sequencer?'sequencer':'orbit';
let ffpos=[0,3,14],ffyaw=-Math.PI/2,ffpitch=0;
const keysDown=new Set();
let showGrid=true,showAxes=false,wireframe=false,showPath=false;
let selEntity=null,kindFilter='all';
let playing=false,tCur=0,playSpeed=1,loopOn=true,interp='linear';
let lastTs=0;
let dragLook=false,lx=0,ly=0;
cv.addEventListener('mousedown',e=>{if(camMode==='sequencer')setOrbitMode();dragging=true;dragLook=(camMode==='freefly');lx=e.clientX;ly=e.clientY;cv.style.cursor='grabbing';});
let dragging=false;
addEventListener('mouseup',()=>{dragging=false;dragLook=false;cv.style.cursor='grab';});
addEventListener('mousemove',e=>{if(!dragging)return;
const dx=(e.clientX-lx)*0.005,dy=(e.clientY-ly)*0.005;lx=e.clientX;ly=e.clientY;
if(dragLook){ffyaw+=dx;ffpitch=Math.max(-1.5,Math.min(1.5,ffpitch-dy*2));}
else{orbit.theta+=dx;orbit.phi=Math.max(0.05,Math.min(3.0,orbit.phi-dy));}
if(!playing)draw();});
cv.addEventListener('wheel',e=>{e.preventDefault();setOrbitMode();orbit.dist=Math.max(1,Math.min(200,orbit.dist*(e.deltaY>0?1.1:0.9)));draw();},{passive:false});
const CODE2KEY={KeyW:'w',KeyA:'a',KeyS:'s',KeyD:'d',KeyQ:'q',KeyE:'e',KeyF:'f',ShiftLeft:'shift',ShiftRight:'shift'};
function normKey(e){return CODE2KEY[e.code]||((e.key||'').toLowerCase());}
addEventListener('keydown',e=>{if(e.repeat)return;const k=normKey(e);if(k)keysDown.add(k);
if(k==='f')toggleFreeFly();
else if(camMode==='freefly')ensureLoop();});
addEventListener('keyup',e=>{const k=normKey(e);if(k)keysDown.delete(k);});
function flyStep(dt){const sp=(keysDown.has('shift')?16:5)*dt;
const fw=[Math.cos(ffpitch)*Math.cos(ffyaw),Math.sin(ffpitch),Math.cos(ffpitch)*Math.sin(ffyaw)];
const rt=norm(cross(fw,[0,1,0]));
if(keysDown.has('w'))ffpos=add(ffpos,mul(fw,sp));
if(keysDown.has('s'))ffpos=sub(ffpos,mul(fw,sp));
if(keysDown.has('a'))ffpos=sub(ffpos,mul(rt,sp));
if(keysDown.has('d'))ffpos=add(ffpos,mul(rt,sp));
if(keysDown.has('q'))ffpos[1]-=sp;
if(keysDown.has('e'))ffpos[1]+=sp;}
function kfs(){return (SCENE.sequencer&&SCENE.sequencer.keyframes||[]).slice().sort((a,b)=>a.t-b.t);}
function catmull(p0,p1,p2,p3,u){return 0.5*((2*p1)+(p2-p0)*u+(2*p0-5*p1+4*p2-p3)*u*u+(3*p1-p0-3*p2+p3)*u*u*u);}
function camAt(t){const K=kfs();if(!K.length)return null;if(t<=K[0].t)return[K[0].cameraPos,K[0].lookAt];if(t>=K[K.length-1].t)return[K[K.length-1].cameraPos,K[K.length-1].lookAt];
if(interp==='smooth'&&K.length>=3){let idx=0;for(let i=0;i<K.length-1;i++){if(K[i].t<=t&&t<=K[i+1].t){idx=i;break;}}
const p0=K[Math.max(idx-1,0)],p1=K[idx],p2=K[Math.min(idx+1,K.length-1)],p3=K[Math.min(idx+2,K.length-1)];
const span=p2.t-p1.t,u=span<=0?0:(t-p1.t)/span;
return[p1.cameraPos.map((v,j)=>catmull(p0.cameraPos[j],v,p2.cameraPos[j],p3.cameraPos[j],u)),p1.lookAt.map((v,j)=>catmull(p0.lookAt[j],v,p2.lookAt[j],p3.lookAt[j],u))];}
for(let i=0;i<K.length-1;i++){const a=K[i],b=K[i+1];if(a.t<=t&&t<=b.t){const u=(t-a.t)/((b.t-a.t)||1);return[a.cameraPos.map((v,j)=>v+(b.cameraPos[j]-v)*u),a.lookAt.map((v,j)=>v+(b.lookAt[j]-v)*u)];}}
return[K[K.length-1].cameraPos,K[K.length-1].lookAt];}
const tl=document.getElementById('tl'),btn=document.getElementById('play'),tn=document.getElementById('tn');
if(btn)btn.onclick=()=>{playing=!playing;btn.textContent=playing?'pause':'play';if(playing){camMode='sequencer';modeLabel();ensureLoop();}};
if(tl)tl.oninput=()=>{camMode='sequencer';modeLabel();tCur=parseFloat(tl.value);if(tn)tn.textContent='t='+tCur.toFixed(2)+'s';draw();};
function setSpeed(v){playSpeed=v;for(const b of document.querySelectorAll('.spd'))b.textContent=(b.textContent===v+'x'?'●':'')+v+'x';}
for(const b of document.querySelectorAll('.spd'))b.onclick=()=>setSpeed(parseFloat(b.dataset.v));
const ib=document.getElementById('interp');if(ib)ib.onclick=()=>{interp=ib.dataset.on==='smooth'?'linear':'smooth';ib.dataset.on=interp;ib.textContent='interp: '+interp;};
const lb=document.getElementById('loopbtn');if(lb)lb.onclick=()=>{loopOn=!loopOn;lb.textContent='loop: '+(loopOn?'on':'off');};
const gb=document.getElementById('gridbtn');if(gb)gb.onclick=()=>{showGrid=!showGrid;draw();};
const ab=document.getElementById('axesbtn');if(ab)ab.onclick=()=>{showAxes=!showAxes;draw();};
const wb=document.getElementById('wirebtn');if(wb)wb.onclick=()=>{wireframe=!wireframe;draw();};
const pb=document.getElementById('pathbtn');if(pb)pb.onclick=()=>{showPath=!showPath;draw();};
const mb=document.getElementById('modebtn');
function modeLabel(){if(mb)mb.textContent=camMode==='freefly'?'mode: free-fly (F)':(camMode==='sequencer'?'mode: sequencer':'mode: orbit (F)');}
function currentCam(){if(camMode==='freefly'){const fw=[Math.cos(ffpitch)*Math.cos(ffyaw),Math.sin(ffpitch),Math.cos(ffpitch)*Math.sin(ffyaw)];return[ffpos.slice(),add(ffpos.slice(),fw)];}
if(camMode==='sequencer'&&SCENE.sequencer){const c=camAt(tCur);if(c)return c;}
const t=orbit.target,d=orbit.dist;
return[[t[0]+d*Math.sin(orbit.phi)*Math.sin(orbit.theta),t[1]+d*Math.cos(orbit.phi),t[2]+d*Math.sin(orbit.phi)*Math.cos(orbit.theta)],t];}
function syncOrbitFromCam(){const c=currentCam();const off=sub(c[0],c[1]);const d=Math.hypot(off[0],off[1],off[2])||0.001;
orbit.target=c[1].slice();orbit.dist=Math.max(1,Math.min(200,d));
orbit.phi=Math.max(0.05,Math.min(3.0,Math.acos(Math.max(-1,Math.min(1,off[1]/d)))));
orbit.theta=Math.atan2(off[0],off[2]);}
function syncFreeFlyFromCam(){const c=currentCam();const fw=norm(sub(c[1],c[0]));
ffpos=c[0].slice();ffyaw=Math.atan2(fw[2],fw[0]);
ffpitch=Math.max(-1.5,Math.min(1.5,Math.asin(Math.max(-1,Math.min(1,fw[1])))));}
function setOrbitMode(){if(camMode!=='orbit')syncOrbitFromCam();camMode='orbit';playing=false;if(btn)btn.textContent='play';modeLabel();draw();}
function setFreeFlyMode(){syncFreeFlyFromCam();camMode='freefly';playing=false;if(btn)btn.textContent='play';modeLabel();ensureLoop();draw();}
function toggleFreeFly(){if(camMode==='freefly')setOrbitMode();else setFreeFlyMode();}
if(mb)mb.onclick=toggleFreeFly;
const snap=document.getElementById('snapbtn');if(snap)snap.onclick=()=>{const a=document.createElement('a');a.download=(SCENE.id||'scene')+'-snapshot.png';a.href=cv.toDataURL('image/png');a.click();};
const kf=document.getElementById('kindfilter');
function teleportTo(p){orbit.target=[p[0],p[1],p[2]];orbit.dist=6;orbit.theta=0.7;orbit.phi=1.1;
ffpos=[p[0],p[1]+1.5,p[2]+4];camMode='orbit';playing=false;if(btn)btn.textContent='play';modeLabel();draw();}
function buildEntityList(){const ul=document.getElementById('entlist');while(ul.firstChild)ul.removeChild(ul.firstChild);
const ents=SCENE.entities||[];
for(let i=0;i<ents.length;i++){const e=ents[i];
if(kindFilter!=='all'&&e.kind!==kindFilter)continue;
const li=document.createElement('li');
const b=document.createElement('button');b.textContent=e.name;
if(selEntity===i)b.className='sel';
b.onclick=()=>{selEntity=i;buildEntityList();draw();};
li.appendChild(b);ul.appendChild(li);}}
if(kf){kf.onchange=()=>{kindFilter=kf.value;buildEntityList();};
while(kf.options.length>0)kf.removeChild(kf.lastChild);
for(const k of ['all','primitive','light','camera','spawn','goal','poi']){const o=document.createElement('option');o.value=k;o.textContent=k;kf.appendChild(o);}}
function fmtV(v){return v.map(x=>(typeof x==='number'?Math.round(x*100)/100:x)).join(', ');}
function showInspector(){const box=document.getElementById('inspector');while(box.firstChild)box.removeChild(box.firstChild);
if(selEntity===null||!SCENE.entities||!SCENE.entities[selEntity])return;
const e=SCENE.entities[selEntity];
const rows=[['name',e.name],['kind',e.kind],['shape',e.shape],['position',fmtV(e.position||[])],['rotationDeg',e.rotationDeg?fmtV(e.rotationDeg):'-'],['scale',fmtV(e.scale||[1,1,1])],['color',e.color||'-'],['physics',e.physics||'-'],['tags',(e.tags||[]).join(' ')],['assetPath',e.assetPath||'-']];
for(const[k,v]of rows){const d=document.createElement('div');const b=document.createElement('b');b.textContent=k+': ';d.appendChild(b);d.appendChild(document.createTextNode(String(v)));box.appendChild(d);}}
function gridF(){const f=[],half=12,step=2,wdt=0.03;
for(let k=-6;k<=6;k++){const c=k*step;
f.push([[[c-wdt,0.002,-half],[c+wdt,0.002,-half],[c+wdt,0.002,half],[c-wdt,0.002,half]],[105,112,122]]);
f.push([[[ -half,0.002,c-wdt],[half,0.002,c-wdt],[half,0.002,c+wdt],[-half,0.002,c+wdt]],[105,112,122]]);}
return f;}
let loopRunning=false;
function ensureLoop(){if(loopRunning)return;loopRunning=true;lastTs=0;requestAnimationFrame(frameLoop);}
function frameLoop(ts){const active=playing||(camMode==='freefly'&&keysDown.size>0);
if(!active){loopRunning=false;lastTs=0;return;}
let dt=lastTs?(ts-lastTs)/1000:1/60;lastTs=ts;dt=Math.max(0.005,Math.min(0.1,dt));
if(playing&&SCENE.sequencer){tCur+=dt*playSpeed;const dur=SCENE.sequencer.durationSec||1;
if(tCur>dur){if(loopOn)tCur=0;else{tCur=dur;playing=false;if(btn)btn.textContent='play';}}
if(tl)tl.value=tCur;if(tn)tn.textContent='t='+tCur.toFixed(2)+'s';}
if(camMode==='freefly')flyStep(dt);
draw();requestAnimationFrame(frameLoop);}
function draw(){
const g=ctx.createLinearGradient(0,0,0,H);const sk=SKY[(SCENE.environment&&SCENE.environment.sky)||'clear-day']||SKY['clear-day'];
g.addColorStop(0,'rgb('+sk[0]+')');g.addColorStop(1,'rgb('+((SCENE.environment&&SCENE.environment.ocean)?'29,53,87':sk[1])+')');
ctx.fillStyle=g;ctx.fillRect(0,0,W,H);
let camPos,camLook;
if(camMode==='sequencer'&&SCENE.sequencer){const c=camAt(tCur);if(c){camPos=c[0];camLook=c[1];}}
if(camMode==='freefly'){camPos=ffpos.slice();const fw=[Math.cos(ffpitch)*Math.cos(ffyaw),Math.sin(ffpitch),Math.cos(ffpitch)*Math.sin(ffyaw)];camLook=add(camPos,fw);}
if(!camPos){const t=orbit.target,d=orbit.dist;camPos=[t[0]+d*Math.sin(orbit.phi)*Math.sin(orbit.theta),t[1]+d*Math.cos(orbit.phi),t[2]+d*Math.sin(orbit.phi)*Math.cos(orbit.theta)];camLook=t;}
const fwd=norm(sub(camLook,camPos)),right=norm(cross(fwd,[0,1,0])),up=cross(right,fwd);
const focal=(H/2)/Math.tan(Math.PI/6),near=0.05;
const sun=(SUN[(SCENE.environment&&SCENE.environment.sky)||'clear-day']||SUN['clear-day']);
const weather=((SCENE.environment&&SCENE.environment.weather)||'none');
const tint=TINT[weather]||null;
const lights=(SCENE.entities||[]).filter(e=>e.kind==='light').map(e=>[e.position,ecolor(e)]);
function proj(p){const d=sub(p,camPos),z=dot(d,fwd);if(z<=near)return null;return[W/2+dot(d,right)*focal/z,H/2-dot(d,up)*focal/z,z];}
function lam(c,n){let a=0.25+sun[3]*0.75*Math.max(0,dot(n,norm(sun)));for(const[lp]of lights){const tl2=sub(lp,c),dist=Math.hypot(tl2[0],tl2[1],tl2[2])+1e-6;a+=0.5*sun[3]*Math.max(0,dot(n,mul(tl2,1/dist)))/(1+dist*dist/200);}return Math.min(a,1.6);}
function shadeCol(col,amt){if(!tint)return col.map(v=>Math.max(0,Math.min(255,v*amt|0)));
return col.map((v,j)=>Math.max(0,Math.min(255,(v*(1-tint[1])+tint[0][j]*255*tint[1])*amt|0)));}
const items=[];
const ents=SCENE.entities||[];
for(let ei=0;ei<ents.length;ei++){const e=ents[ei];const pr=entityPrims(e);
const isSel=(selEntity===ei);
for(const[pts,col]of pr.f){const pj=pts.map(proj);if(pj.some(p=>!p))continue;
const cen=mul(pts.reduce((a,p)=>[a[0]+p[0]/pts.length,a[1]+p[1]/pts.length,a[2]+p[2]/pts.length],[0,0,0]),1);
let n=norm(cross(sub(pts[1],pts[0]),sub(pts[2],pts[0])));if(dot(n,sub(camPos,cen))<0)n=mul(n,-1);
const dep=pj.reduce((a,p)=>a+p[2],0)/pj.length;const sh=lam(cen,n);const fc=shadeCol(col,sh);
items.push({d:dep,fn:()=>{ctx.beginPath();ctx.moveTo(pj[0][0],pj[0][1]);for(let i=1;i<pj.length;i++)ctx.lineTo(pj[i][0],pj[i][1]);ctx.closePath();
if(wireframe){ctx.strokeStyle='rgb('+fc.join(',')+')';ctx.lineWidth=isSel?2:1;ctx.stroke();}
else{ctx.fillStyle='rgb('+fc.join(',')+')';ctx.fill();}
if(isSel){ctx.strokeStyle='#ffffff';ctx.lineWidth=2;ctx.stroke();}}});}
for(const[c,r,col]of pr.s){const p=proj(c);if(!p)continue;const rp=r*focal/p[2];if(rp<0.5)continue;const sh=lam(c,norm(sub(camPos,c)));const fc=shadeCol(col,sh);
items.push({d:p[2],fn:()=>{ctx.beginPath();ctx.arc(p[0],p[1],rp,0,7);
if(wireframe){ctx.strokeStyle='rgb('+fc.join(',')+')';ctx.lineWidth=isSel?2:1;ctx.stroke();}
else{ctx.fillStyle='rgb('+fc.join(',')+')';ctx.fill();}
if(isSel){ctx.strokeStyle='#ffffff';ctx.lineWidth=2;ctx.stroke();}}});}}
if(showGrid)for(const[pts,col]of gridF()){const pj=pts.map(proj);if(pj.some(p=>!p))continue;
items.push({d:pj.reduce((a,p)=>a+p[2],0)/pj.length+0.02,fn:()=>{ctx.beginPath();ctx.moveTo(pj[0][0],pj[0][1]);for(let i=1;i<pj.length;i++)ctx.lineTo(pj[i][0],pj[i][1]);ctx.closePath();ctx.strokeStyle='rgba('+col.join(',')+',0.55)';ctx.lineWidth=1;ctx.stroke();}});}
if(showAxes){const o=[0,0.01,0],L=3;const ax=[[[o,[L,0.01,0]],[255,80,80]],[[o,[0.01,L,0]],[80,255,80]],[[o,[0,0.01,L]],[80,140,255]]];
for(const[[a,b],col]of ax){const pa=proj(a),pb2=proj(b);if(!pa||!pb2)continue;
items.push({d:(pa[2]+pb2[2])/2-0.03,fn:()=>{ctx.beginPath();ctx.moveTo(pa[0],pa[1]);ctx.lineTo(pb2[0],pb2[1]);ctx.strokeStyle='rgb('+col.join(',')+')';ctx.lineWidth=2;ctx.stroke();}});}}
if(showPath&&SCENE.sequencer){const K=kfs();
const pp=K.map(kf2=>proj(kf2.cameraPos)).filter(p=>p);
if(pp.length>1)items.push({d:1e9,fn:()=>{ctx.beginPath();ctx.moveTo(pp[0][0],pp[0][1]);for(let i=1;i<pp.length;i++)ctx.lineTo(pp[i][0],pp[i][1]);ctx.strokeStyle='#ffd60a';ctx.lineWidth=1.5;ctx.stroke();
for(let i=0;i<K.length;i++){const p=proj(K[i].cameraPos);if(!p)continue;ctx.beginPath();ctx.arc(p[0],p[1],4,0,7);ctx.fillStyle='#ffd60a';ctx.fill();}}});}
for(let ei=0;ei<ents.length;ei++){const e=ents[ei];if(e.kind!=='poi'&&e.kind!=='goal'&&e.kind!=='spawn'&&e.kind!=='camera')continue;
const p=proj(e.position||[0,0,0]);if(!p)continue;
items.push({d:p[2]-0.01,fn:()=>{ctx.beginPath();ctx.arc(p[0],p[1],6,0,7);ctx.strokeStyle='#00b4d8';ctx.lineWidth=2;ctx.stroke();ctx.fillStyle='#fff';ctx.font='12px monospace';ctx.fillText(e.name,p[0]+9,p[1]+4);}});}
items.sort((a,b)=>b.d-a.d);for(const it of items)it.fn();
if(weather==='rain'||weather==='snow'){ctx.fillStyle=weather==='rain'?'rgba(160,190,230,0.5)':'rgba(255,255,255,0.8)';
const n=weather==='rain'?120:80;let seed=12345;function rnd(){seed=(seed*1103515245+12345)&0x7fffffff;return seed/0x7fffffff;}
for(let i=0;i<n;i++){const x=rnd()*W,y=rnd()*H;
if(weather==='rain')ctx.fillRect(x,y,1.5,9);else{ctx.beginPath();ctx.arc(x,y,1.6,0,7);ctx.fill();}}}}
buildEntityList();
modeLabel();
function refreshPanels(){showInspector();}
const _draw=draw;draw=function(){_draw();showInspector();};
window.__FORGE_STATE__={get camMode(){return camMode;},get playing(){return playing;},get ffpos(){return ffpos.slice();},get orbit(){return JSON.parse(JSON.stringify(orbit));},get tCur(){return tCur;},get keys(){return Array.from(keysDown);}};
draw();
"""


def _build_poi_buttons(spec: dict) -> str:
    """POI/anchor teleport buttons for poi/spawn/goal/camera entities (DOM-built, no innerHTML)."""
    return "POI_BUTTONS = true;"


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
        "<button id='play'>play</button>"
        f"<input id='tl' type='range' min='0' max='{_fmt_num(float(spec['sequencer']['durationSec']))}' step='0.01' value='0'>"
        "<span id='tn'>t=0.00s</span><br>"
        "<button class='spd' data-v='0.5'>0.5x</button> "
        "<button class='spd' data-v='1'>1x</button> "
        "<button class='spd' data-v='2'>2x</button><br>"
        "<button id='interp' data-on='linear'>interp: linear</button> "
        "<button id='loopbtn'>loop: on</button>"
        if has_seq
        else ""
    )
    js = PREVIEW_JS  # SCENE is embedded as a JS object literal in the same script block.
    # Single <script>...</script> pair: SCENE is inlined via _embed_json, which
    # escapes < > U+2028 U+2029, so scene_json can never contain a literal
    # "</script>". The document therefore holds exactly one real script open/
    # close pair (Phase 0 XSS-inventory contract) and node --check validates
    # the exact browser JS.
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
button{{background:#222;color:#ddd;border:1px solid #444;border-radius:4px;padding:2px 6px;margin:1px;font:12px monospace;cursor:pointer}}
button.sel{{background:#0b525b;border-color:#00b4d8}}
#poi button{{display:block;width:100%;text-align:left;margin:2px 0}}
#entlist{{list-style:none;margin:4px 0;padding:0;max-height:24vh;overflow:auto}}
#inspector div{{margin:1px 0}}
h4{{margin:8px 0 2px}}
</style>
</head>
<body>
<canvas id="c"></canvas>
<div id="ui">
<b>{title}</b><br>
{seq_ctrl}
<button id="gridbtn">grid: on</button> <button id="axesbtn">axes: off</button> <button id="wirebtn">wireframe: off</button> <button id="pathbtn">path: off</button><br>
<button id="modebtn">mode: orbit (F)</button> <button id="snapbtn">snapshot PNG</button>
<div>drag: orbit &middot; wheel: zoom &middot; free-fly: WASD+QE, Shift boost, F toggle</div>
</div>
<div id="panel">
<h4>teleport (POI / anchors)</h4>
<div id="poi"></div>
<h4>entities <select id="kindfilter"></select></h4>
<ul id="entlist"></ul>
<div id="inspector"></div>
<h4>playtestAssertions</h4>
<ul>{assertion_rows or "<li>(none)</li>"}</ul>
</div>
<script>
"use strict";
const SCENE={scene_json};
{js}
// POI / anchor teleport panel: buttons for every poi/spawn/goal/camera entity.
(function(){{
const panel=document.getElementById('poi');
const anchors=(SCENE.entities||[]).map((e,i)=>[e,i]).filter(([e])=>['poi','spawn','goal','camera'].includes(e.kind));
for(const [e,i] of anchors){{
const b=document.createElement('button');
b.textContent=e.kind+': '+e.name;
b.onclick=function(){{
  teleportTo(e.position||[0,0,0]);
  selEntity=i;buildEntityList();showInspector();draw();
}};
panel.appendChild(b);
}}
if(!anchors.length){{const d=document.createElement('div');d.textContent='(no poi/spawn/goal/camera entities)';panel.appendChild(d);}}
}})();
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


def _audio_bed_filter(bed: str, duration: float, fade: float = 0.4) -> str:
    """Deterministic procedural lavfi audio bed expression (no external input)."""
    fade_in = round(min(fade, max(0.05, duration / 4)), 3)
    fade_out_start = round(max(0.05, duration - fade_in), 3)
    if bed == "ambient":
        # Layered low-frequency drift: deterministic sines, no randomness.
        expr = (
            "0.16*sin(2*PI*55*t)+0.09*sin(2*PI*82.5*t+0.7)"
            "+0.06*sin(2*PI*110*t+1.3)+0.05*sin(2*PI*165*t+2.1)"
        )
    elif bed == "pulse":
        expr = "0.22*sin(2*PI*48*t)*pow(abs(sin(PI*t)),0.35)"
    else:
        raise ForgeError(f"invalid --audio-bed: expected none|ambient|pulse")
    return (
        f"aevalsrc='{expr}':s=44100:d={duration:.6f},"
        f"afade=t=in:d={fade_in:.3f},afade=t=out:st={fade_out_start:.3f}:d={fade_in:.3f}"
    )


def _install_output(tmp_path: Path, out_abs: Path, orig_mode: int | None) -> None:
    """Atomically install a rendered temp file at out_abs, preserving mode."""
    try:
        if orig_mode is not None:
            os.chmod(tmp_path, orig_mode)
        os.replace(tmp_path, out_abs)
    except OSError as exc:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise ForgeError(f"cannot install {out_abs}: {exc}") from exc


def cmd_render(args) -> int:
    data = _load_json(args.spec)
    errors = validate_spec(data, args.spec)
    if errors:
        raise ForgeError("spec validation failed:\n  - " + "\n  - ".join(errors))
    seq = data.get("sequencer")
    if not seq:
        raise ForgeError(f"{args.spec}: sequencer is required for render-preview")

    interp = _strict_choice(args.interpolation, "--interpolation", ("linear", "smooth"))
    crf = _strict_ascii_int(args.crf, "--crf", 14, 35)
    bed = _strict_choice(args.audio_bed, "--audio-bed", ("none", "ambient", "pulse"))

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

    # Pre-validate BOTH outputs (resolve + regular-file check) before ffmpeg
    # runs; the try/finally below guarantees no temp artifact survives a
    # failure at any later stage (including _install_output on e.g.
    # /proc/self/mem or a read-only directory).
    out_abs = _resolve_write_target(args.out)
    if not out_abs.is_absolute():
        out_abs = Path(os.getcwd()) / out_abs
    orig_mode = _require_regular_target(out_abs)
    out_abs.parent.mkdir(parents=True, exist_ok=True)

    gif_out = None
    gif_orig_mode = None
    if args.gif_out:
        gif_out = _resolve_write_target(args.gif_out)
        if not gif_out.is_absolute():
            gif_out = Path(os.getcwd()) / gif_out
        gif_orig_mode = _require_regular_target(gif_out)
        gif_out.parent.mkdir(parents=True, exist_ok=True)
        # Same target for both outputs would let the GIF install clobber the
        # MP4 (or vice versa); reject before ffmpeg runs or any file is made.
        if out_abs.resolve(strict=False) == gif_out.resolve(strict=False) or os.path.realpath(
            out_abs
        ) == os.path.realpath(gif_out):
            raise ForgeError("--out and --gif-out must be different paths")

    ffmpeg = shutil.which("ffmpeg")
    tmp_mp4 = out_abs.parent / f"{out_abs.name}.tmp{os.getpid()}.mp4"
    vcmd = [
        "-y",
        "-loglevel",
        "error",
        "-framerate",
        str(fps),
        "-i",
        "frame_%05d.ppm",
    ]
    if bed != "none":
        vcmd += ["-f", "lavfi", "-i", _audio_bed_filter(bed, duration)]
    cmd = vcmd + [
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        str(crf),
    ]
    if bed != "none":
        cmd += ["-c:a", "aac", "-b:a", "96k", "-shortest"]
    cmd += [str(tmp_mp4)]

    if args.dry_run:
        plan = {
            "frames": n_frames,
            "fps": fps,
            "resolution": [w, h],
            "durationSec": duration,
            "interpolation": interp,
            "crf": crf,
            "overlayHud": bool(args.overlay_hud),
            "audioBed": bed,
            "gifOut": str(gif_out) if gif_out else None,
            "output": str(out_abs),
            "ffmpeg": [ffmpeg or "ffmpeg", *cmd],
        }
        print(json.dumps(plan, indent=2))
        return 0

    if ffmpeg is None:
        raise ForgeError("ffmpeg not found on PATH (required for render-preview)")

    tmp_gif: Path | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="forge_ctl_") as tmpdir:
            tmp = Path(tmpdir)
            for i in range(n_frames):
                t = duration * i / n_frames
                cam_pos, look_at = _cam_interp(seq, t, interp)
                buf = bytearray(render_frame(data, w, h, cam_pos, look_at))
                if args.overlay_hud:
                    draw_hud(buf, w, h, hud_lines_for(data, i, n_frames, fps))
                (tmp / f"frame_{i:05d}.ppm").write_bytes(_ppm(w, h, bytes(buf)))
            proc = subprocess.run(
                [ffmpeg, *cmd],
                cwd=tmpdir,
                capture_output=True,
                timeout=600,
            )
            if proc.returncode != 0:
                tail = proc.stderr.decode("utf-8", "replace")[-800:]
                raise ForgeError(f"ffmpeg failed (exit {proc.returncode}): {tail}")

            if gif_out is not None:
                tmp_pal = tmp / "palette.png"
                tmp_gif = tmp / "out.gif"
                scale_f = f"scale=trunc(iw/2)*2:trunc(ih/2)*2:flags=lanczos"
                pal = subprocess.run(
                    [
                        ffmpeg, "-y", "-loglevel", "error",
                        "-framerate", str(fps), "-i", "frame_%05d.ppm",
                        "-vf", f"{scale_f},palettegen",
                        str(tmp_pal),
                    ],
                    cwd=tmpdir,
                    capture_output=True,
                    timeout=600,
                )
                if pal.returncode != 0:
                    tail = pal.stderr.decode("utf-8", "replace")[-800:]
                    raise ForgeError(f"ffmpeg palettegen failed (exit {pal.returncode}): {tail}")
                gif = subprocess.run(
                    [
                        ffmpeg, "-y", "-loglevel", "error",
                        "-framerate", str(fps), "-i", "frame_%05d.ppm",
                        "-i", "palette.png",
                        "-lavfi", f"{scale_f} [x]; [x][1:v] paletteuse",
                        str(tmp_gif),
                    ],
                    cwd=tmpdir,
                    capture_output=True,
                    timeout=600,
                )
                if gif.returncode != 0:
                    tail = gif.stderr.decode("utf-8", "replace")[-800:]
                    raise ForgeError(f"ffmpeg paletteuse failed (exit {gif.returncode}): {tail}")
                _install_output(tmp_gif, gif_out, gif_orig_mode)

            _install_output(tmp_mp4, out_abs, orig_mode)
            size = out_abs.stat().st_size if out_abs.exists() else 0
            if size == 0:
                raise ForgeError(f"render produced empty output: {out_abs} (0 bytes)")
    except BaseException:
        # Unlink leftover temps no matter where the pipeline failed, so a bad
        # --gif-out (e.g. /proc/self/mem) never leaves tmp_mp4 behind.
        for leftover in (tmp_mp4, tmp_gif):
            if leftover is None:
                continue
            try:
                leftover.unlink()
            except OSError:
                pass
        raise
    msg = f"OK rendered {n_frames} frames -> {out_abs} ({size} bytes)"
    if gif_out:
        msg += f", gif -> {gif_out} ({gif_out.stat().st_size} bytes)"
    print(msg)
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
    rp.add_argument("--interpolation", default="linear", help="camera interpolation: linear|smooth (Catmull-Rom)")
    rp.add_argument("--crf", default="23", help="x264 constant rate factor, integer 14..35")
    rp.add_argument("--overlay-hud", action="store_true", help="burn a pure-Python 5x7 bitmap HUD (scene/track/frame/timecode)")
    rp.add_argument("--audio-bed", default="none", help="procedural AAC audio bed: none|ambient|pulse")
    rp.add_argument("--gif-out", default=None, help="also emit a 2-pass palettegen/paletteuse GIF here")
    rp.add_argument("--dry-run", action="store_true", help="print the JSON render plan without writing files")
    rp.set_defaults(func=cmd_render)

    cp = sub.add_parser("compile-talos-stub", help="Compile a deterministic .talos IR + TypeScript scaffold")
    cp.add_argument("spec", help="scene spec JSON file")
    cp.add_argument("--out", required=True, help="output directory or .talos file path")
    cp.set_defaults(func=cmd_compile)

    bs = sub.add_parser(
        "blender-script",
        help="Emit a deterministic standalone Blender bpy script from a scene spec",
    )
    bs.add_argument("spec", help="scene spec JSON file")
    bs.add_argument("--out", required=True, help="output .py path")
    bs.add_argument("--engine", default="eevee", help="render engine: cycles|eevee (default eevee)")
    bs.add_argument("--samples", default="32", help="Cycles samples, integer 1..512")
    bs.add_argument("--render-out", default=None, help="path the Blender script should render a still to")
    bs.add_argument("--export-glb", default=None, help="path the Blender script should export a GLB to")
    bs.set_defaults(func=_cmd_blender_script)

    bm = sub.add_parser(
        "blender-mcp-plan",
        help="Print a structured Blender MCP execution plan for a scene spec",
    )
    bm.add_argument("spec", help="scene spec JSON file")
    bm.add_argument("--engine", default="eevee", help="render engine: cycles|eevee (default eevee)")
    bm.add_argument("--samples", default="32", help="Cycles samples, integer 1..512")
    bm.add_argument("--export-glb", default=None, help="path the MCP plan should export a GLB to")
    bm.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    bm.set_defaults(func=_cmd_blender_mcp_plan)

    cr = sub.add_parser(
        "compose-reel",
        help="Compose 2+ scene specs into a single normalized MP4 reel via ffmpeg",
    )
    cr.add_argument("specs", nargs="+", help="scene spec JSON files (>= 2, each with a sequencer)")
    cr.add_argument("--out", required=True, help="output .mp4 path")
    cr.add_argument("--scale", default=None, help="W or WxH, 16..1920 each; default 480p-class from first clip aspect")
    cr.add_argument("--fps", default=None, help="uniform output fps, integer 12..60 (default 24)")
    cr.add_argument("--max-frames-per-clip", default=None, help="cap frames per clip, integer 2..1800")
    cr.add_argument("--transition", default="cut", help="clip transition: cut|fade")
    cr.add_argument("--transition-sec", default=None, help="fade duration in seconds, 0.2..2.0 (default 0.5)")
    cr.add_argument("--overlay-hud", action="store_true", help="burn a pure-Python 5x7 bitmap HUD into each clip")
    cr.add_argument("--audio-bed", default="none", help="procedural AAC audio bed: none|ambient|pulse")
    cr.add_argument("--crf", default=None, help="x264 constant rate factor, integer 14..35 (default 23)")
    cr.add_argument("--dry-run", action="store_true", help="print the JSON compose plan without writing files")
    cr.set_defaults(func=_cmd_compose_reel)
    return p


def _cmd_blender_script(args) -> int:
    return _import_sibling("forge_blender").cmd_blender_script(args)


def _cmd_blender_mcp_plan(args) -> int:
    return _import_sibling("forge_blender").cmd_blender_mcp_plan(args)


def _cmd_compose_reel(args) -> int:
    return _import_sibling("forge_ffmpeg").cmd_compose_reel(args)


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