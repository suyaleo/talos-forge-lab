"""Phase 0.5 behavioral tests: upgraded preview, Blender bpy bridge, FFmpeg reel.

Covers: offline HTML studio previewer (node --check, XSS, teleport/inspector/
free-fly/wireframe/grid markers), deterministic blender-script (ast.parse +
compile + code-injection + sha256 determinism), blender-mcp-plan JSON,
render-preview upgrades (smooth interpolation, crf, HUD, AAC audio bed,
palettegen/paletteuse GIF), compose-reel (cut/fade, ffprobe verification),
strict flag parsing, adversarial fuzzing, symlink/relative/mode preservation.
"""

import ast
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FORGE = REPO / "scripts" / "forge_ctl.py"
SPECS = {
    "game-forge": REPO / "tracks/game-forge/specs/arena-dash.scene.json",
    "cinema-lab": REPO / "tracks/cinema-lab/specs/orbit-teaser.scene.json",
    "twin-studio": REPO / "tracks/twin-studio/specs/studio-room.scene.json",
}
HAS_FFMPEG = shutil.which("ffmpeg") is not None
HAS_NODE = shutil.which("node") is not None

ARENA_SEQUENCED = {
    "durationSec": 3,
    "fps": 24,
    "resolution": "1920x1080",
    "keyframes": [
        {"t": 0, "cameraPos": [0, 3, -12], "lookAt": [0, 1, 0]},
        {"t": 1.5, "cameraPos": [4, 2.5, -6], "lookAt": [0, 1, 0]},
        {"t": 3, "cameraPos": [0, 2, 8], "lookAt": [0, 1.5, 8]},
    ],
}


def run_cli(*args, cwd=None):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8:strict"
    proc = subprocess.run(
        [sys.executable, str(FORGE), *args],
        capture_output=True,
        cwd=str(cwd) if cwd else None,
        env=env,
        timeout=600,
    )
    return proc


def out(proc):
    return proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")


def err(proc):
    return proc.stderr.decode("utf-8", "replace")


def load_valid_spec():
    with open(SPECS["game-forge"], encoding="utf-8") as fh:
        return json.load(fh)


def write_spec(tmp: Path, mutate, name="mutant.scene.json"):
    spec = load_valid_spec()
    mutate(spec)
    path = tmp / name
    path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    return path


def sequenced_arena(tmp: Path) -> Path:
    spec = load_valid_spec()
    spec["sequencer"] = ARENA_SEQUENCED
    p = tmp / "arena-seq.scene.json"
    p.write_text(json.dumps(spec), encoding="utf-8")
    return p


def ffprobe(streams=None):
    cmd = ["ffprobe", "-v", "error", "-print_format", "json"]
    if streams:
        cmd += ["-show_streams"]
    cmd += ["-show_format"]
    return cmd


def probe(path):
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
        capture_output=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    return json.loads(proc.stdout.decode())


def extract_js(html: str) -> str:
    m = re.search(r"<script>\n(.*)<\\/script>\n</body>", html, re.S)
    assert m, "no JS block found in preview HTML"
    return m.group(1)


def node_check(js_text: str):
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "check.js"
        p.write_text(js_text, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(p)], capture_output=True, timeout=60)
        return proc.returncode == 0, proc.stderr.decode("utf-8", "replace")


class TestPreviewPhase05(unittest.TestCase):
    def test_studio_preview_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            html_path = Path(tmp) / "p.html"
            proc = run_cli("preview", str(SPECS["twin-studio"]), "--out", str(html_path))
            self.assertEqual(proc.returncode, 0, out(proc))
            html = html_path.read_text(encoding="utf-8")
            self.assertNotIn("http://", html)
            self.assertNotIn("https://", html)
            for marker in (
                "free-fly",          # free-fly mode + toggle button
                "toDataURL",         # PNG snapshot
                "catmull",           # smooth camera interpolation
                "teleportTo",        # POI teleport
                "wireframe",         # wireframe mode
                "kindfilter",        # entity kind filter
                "inspector",         # entity inspector
                "rotationDeg",       # rotation support
                "grid: on",          # ground grid toggle
                "axes: off",         # world axes toggle
                "path: off",         # spline path toggle
                "interp: linear",    # interpolation toggle
                "loop: on",          # loop toggle
                "0.5x", "1x", "2x",  # playback speed
                "fog", "rain", "snow",  # weather tints
                "scene-data",        # embedded JSON data tag
            ):
                self.assertIn(marker, html, marker)
            # exactly one literal </script> (Phase 0 contract) and valid JSON data tag
            self.assertEqual(html.count("</script>"), 1)
            m = re.search(
                r'<script id="scene-data" type="application/json">(.*?)</script>', html, re.S
            )
            self.assertIsNotNone(m)
            data = json.loads(m.group(1))
            self.assertEqual(data["id"], "studio-room")
            # DOM-built UI only: no untrusted innerHTML assignment
            self.assertNotIn("innerHTML", html)

    def test_preview_js_node_check(self):
        if not HAS_NODE:
            self.skipTest("node not installed")
        with tempfile.TemporaryDirectory() as tmp:
            html_path = Path(tmp) / "p.html"
            proc = run_cli("preview", str(SPECS["game-forge"]), "--out", str(html_path))
            self.assertEqual(proc.returncode, 0, out(proc))
            ok, stderr = node_check(extract_js(html_path.read_text(encoding="utf-8")))
            self.assertTrue(ok, stderr)

    def test_preview_xss_payload_node_check(self):
        if not HAS_NODE:
            self.skipTest("node not installed")
        with tempfile.TemporaryDirectory() as tmp:
            payload = '</script><script>alert("pwned")</script>'

            def mutate(s):
                s["title"] = "evil" + payload + "end"
                s["entities"][0]["tags"] = [payload, "<img src=x onerror=alert(1)>"]

            spec_path = write_spec(Path(tmp), mutate)
            html_path = Path(tmp) / "xss.html"
            proc = run_cli("preview", str(spec_path), "--out", str(html_path))
            self.assertEqual(proc.returncode, 0, out(proc))
            html = html_path.read_text(encoding="utf-8")
            self.assertNotIn('</script><script>alert("pwned")</script>', html)
            self.assertEqual(html.count("<script>"), 1)
            self.assertEqual(html.count("</script>"), 1)
            # the JSON data tag stays parseable despite the payload
            m = re.search(
                r'<script id="scene-data" type="application/json">(.*?)</script>', html, re.S
            )
            data = json.loads(m.group(1))
            self.assertEqual(data["entities"][0]["tags"][0], payload)
            ok, stderr = node_check(extract_js(html))
            self.assertTrue(ok, stderr)

    def test_preview_rotation_in_python_renderer(self):
        # rotationDeg must actually move geometry in the software renderer:
        # rotating the visible 'crates' box must change the rendered pixels.
        sys.path.insert(0, str(REPO / "scripts"))
        import forge_ctl as fc

        spec = load_valid_spec()
        crates = next(e for e in spec["entities"] if e["name"] == "crates")
        cam, look = (6, 2.5, -2), (6, 0.5, -6)
        a = fc.render_frame(spec, 160, 120, cam, look)
        crates["rotationDeg"] = [35, 50, 20]
        b = fc.render_frame(spec, 160, 120, cam, look)
        self.assertNotEqual(a, b)

    def test_preview_smooth_vs_linear_interpolation_differ(self):
        sys.path.insert(0, str(REPO / "scripts"))
        import forge_ctl as fc

        with open(SPECS["cinema-lab"], encoding="utf-8") as fh:
            spec = json.load(fh)
        seq = spec["sequencer"]
        t = 0.66
        lin = fc._cam_interp(seq, t, "linear")
        smooth = fc._cam_interp(seq, t, "smooth")
        self.assertNotEqual(lin[0], smooth[0])
        # endpoints identical in both modes
        self.assertEqual(fc._cam_interp(seq, 0, "smooth"), fc._cam_interp(seq, 0, "linear"))
        self.assertEqual(fc._cam_interp(seq, 4, "smooth"), fc._cam_interp(seq, 4, "linear"))


class TestBlenderScript(unittest.TestCase):
    def test_generates_valid_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "b.py"
            proc = run_cli(
                "blender-script", str(SPECS["game-forge"]), "--out", str(script),
                "--engine", "cycles", "--samples", "64",
                "--render-out", str(Path(tmp) / "r.png"),
                "--export-glb", str(Path(tmp) / "a.glb"),
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            src = script.read_text(encoding="utf-8")
            ast.parse(src)
            compile(src, "<blender>", "exec")
            for marker in (
                "bpy", "SPEC_DATA", "OPTIONS", "Principled BSDF",
                "CYCLES", "export_scene.gltf",
                "arena-dash", "moving-platform",
            ):
                self.assertIn(marker, src)
            # arena-dash has no sequencer: the bpy script must skip camera
            # keyframing entirely rather than emit broken code.
            self.assertIn("def setup_sequencer():\n    return None", src)

    def test_sequenced_spec_gets_camera_track(self):
        with tempfile.TemporaryDirectory() as tmp:
            arena = sequenced_arena(Path(tmp))
            script = Path(tmp) / "b.py"
            proc = run_cli("blender-script", str(arena), "--out", str(script))
            self.assertEqual(proc.returncode, 0, out(proc))
            src = script.read_text(encoding="utf-8")
            ast.parse(src)
            for marker in ("TRACK_TO", "keyframe_insert", "TRACK_NEGATIVE_Z", "frame_end"):
                self.assertIn(marker, src)

    def test_deterministic_bytes(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            for d in (a, b):
                proc = run_cli(
                    "blender-script", str(SPECS["cinema-lab"]),
                    "--out", str(Path(d) / "b.py"), "--samples", "128",
                )
                self.assertEqual(proc.returncode, 0, out(proc))
            ha = hashlib.sha256((Path(a) / "b.py").read_bytes()).hexdigest()
            hb = hashlib.sha256((Path(b) / "b.py").read_bytes()).hexdigest()
            self.assertEqual(ha, hb)

    def test_code_injection_neutralized(self):
        # A spec string that would be executable Python if naively interpolated
        # must survive only as inert JSON payload data.
        with tempfile.TemporaryDirectory() as tmp:
            payload = '"; import os; os.system("touch /tmp/forge_pwned"); x = "'

            def mutate(s):
                s["title"] = payload
                s["entities"][0]["name"] = payload + "ent"

            spec_path = write_spec(Path(tmp), mutate)
            script = Path(tmp) / "b.py"
            proc = run_cli("blender-script", str(spec_path), "--out", str(script))
            self.assertEqual(proc.returncode, 0, out(proc))
            src = script.read_text(encoding="utf-8")
            ast.parse(src)
            compile(src, "<blender>", "exec")
            # The payload appears only inside json.loads("...") string literals.
            self.assertIn('SPEC_DATA = json.loads("', src)
            self.assertNotIn('os.system("touch /tmp/forge_pwned"); x = "', src.replace('\\"', '"').replace("\\\\", "\\"))
            # Direct executable-statement injection did not happen:
            self.assertNotIn("\nx = ", src)
            # The payload is recoverable from the JSON literal.
            m = re.search(r'SPEC_DATA = json.loads\("(.*?)"\)\n', src, re.S)
            self.assertIsNotNone(m)
            decoded = m.group(1).replace('\\"', '"').replace("\\\\", "\\")
            data = json.loads(decoded)
            self.assertEqual(data["title"], payload)

    def test_strict_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad_engine in ("vegas", "CYCLES", ""):
                proc = run_cli(
                    "blender-script", str(SPECS["game-forge"]),
                    "--out", str(Path(tmp) / "b.py"), "--engine", bad_engine,
                )
                self.assertEqual(proc.returncode, 1, bad_engine)
                self.assertIn("ERROR:", err(proc))
                self.assertNotIn("Traceback", out(proc))
            for bad_samples in ("0", "513", "abc", "9" * 5000, "٣٢", "32.5"):
                proc = run_cli(
                    "blender-script", str(SPECS["game-forge"]),
                    "--out", str(Path(tmp) / "b.py"), "--samples", bad_samples,
                )
                self.assertEqual(proc.returncode, 1, bad_samples)
                self.assertIn("invalid --samples", err(proc))
                self.assertNotIn("Traceback", out(proc))

    def test_render_out_and_export_glb_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("~nosuchuser_zz/r.png", "/dev/zero", "o\udcffl.glb"):
                proc = run_cli(
                    "blender-script", str(SPECS["game-forge"]),
                    "--out", str(Path(tmp) / "b.py"),
                    "--render-out", bad, "--export-glb", bad.replace("r.png", "x.glb"),
                    cwd=tmp,
                )
                self.assertEqual(proc.returncode, 1, bad)
                self.assertIn("ERROR:", err(proc))
                self.assertNotIn("Traceback", out(proc))

    def test_symlink_and_mode_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "real.py"
            target.write_text("OLD", encoding="utf-8")
            os.chmod(target, 0o640)
            lnk = Path(tmp) / "link.py"
            lnk.symlink_to(target)
            proc = run_cli(
                "blender-script", str(SPECS["twin-studio"]), "--out", str(lnk)
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            self.assertTrue(lnk.is_symlink())
            self.assertEqual(lnk.readlink(), target)
            self.assertNotEqual(target.read_text(encoding="utf-8"), "OLD")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)

    def test_relative_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli(
                "blender-script", str(SPECS["game-forge"]),
                "--out", "sub/rel.py", cwd=tmp,
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            self.assertTrue((Path(tmp) / "sub" / "rel.py").exists())

    def test_invalid_spec_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = write_spec(Path(tmp), lambda s: s.__setitem__("version", "0.9"))
            proc = run_cli(
                "blender-script", str(p), "--out", str(Path(tmp) / "b.py")
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("ERROR:", err(proc))
            self.assertIn("validation", err(proc))


class TestBlenderMcpPlan(unittest.TestCase):
    def test_json_plan(self):
        proc = run_cli(
            "blender-mcp-plan", str(SPECS["cinema-lab"]),
            "--engine", "cycles", "--samples", "256",
            "--export-glb", "/tmp/plan.glb", "--json",
        )
        self.assertEqual(proc.returncode, 0, out(proc))
        plan = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(plan["sceneId"], "orbit-teaser")
        self.assertEqual(plan["engine"], "cycles")
        self.assertEqual(plan["samples"], 256)
        self.assertEqual(plan["preflight"]["mcpServerHint"], "blender-mcp")
        self.assertIsInstance(plan["preflight"]["blenderInstalled"], bool)
        tools = [s["tool"] for s in plan["steps"]]
        self.assertEqual(tools[0], "get_scene_info")
        self.assertIn("execute_blender_code", tools)
        self.assertIn("get_viewport_screenshot", tools)
        # scriptSha256 must match the actual blender-script output byte-for-byte
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "b.py"
            proc2 = run_cli(
                "blender-script", str(SPECS["cinema-lab"]),
                "--out", str(script), "--engine", "cycles", "--samples", "256",
                "--export-glb", "/tmp/plan.glb",
            )
            self.assertEqual(proc2.returncode, 0, out(proc2))
            sha = hashlib.sha256(script.read_bytes()).hexdigest()
            self.assertEqual(plan["scriptSha256"], sha)

    def test_human_readable_default(self):
        proc = run_cli("blender-mcp-plan", str(SPECS["game-forge"]))
        self.assertEqual(proc.returncode, 0, out(proc))
        text = proc.stdout.decode("utf-8")
        self.assertIn("Blender MCP execution plan", text)
        self.assertIn("get_scene_info", text)
        self.assertNotIn("{", text.splitlines()[0])

    def test_strict_options(self):
        for bad in (("vegas", "32"), ("cycles", "0"), ("cycles", "513")):
            proc = run_cli(
                "blender-mcp-plan", str(SPECS["game-forge"]),
                "--engine", bad[0], "--samples", bad[1], "--json",
            )
            self.assertEqual(proc.returncode, 1, bad)
            self.assertIn("ERROR:", err(proc))


class TestRenderPreviewPhase05(unittest.TestCase):
    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_smooth_crf_hud_audio_gif(self):
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "t.mp4"
            gif = Path(tmp) / "t.gif"
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", str(mp4), "--scale", "180", "--max-frames", "24",
                "--interpolation", "smooth", "--crf", "18",
                "--overlay-hud", "--audio-bed", "ambient", "--gif-out", str(gif),
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            info = probe(mp4)
            codecs = {s["codec_type"]: s["codec_name"] for s in info["streams"]}
            self.assertEqual(codecs.get("video"), "h264")
            self.assertEqual(codecs.get("audio"), "aac")
            self.assertTrue(gif.exists())
            self.assertGreater(gif.stat().st_size, 0)
            self.assertEqual(gif.read_bytes()[:6], b"GIF89a"[:3] + gif.read_bytes()[3:6])
            self.assertTrue(gif.read_bytes().startswith(b"GIF8"))

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_pulse_audio_bed(self):
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "p.mp4"
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", str(mp4), "--scale", "120", "--max-frames", "24",
                "--audio-bed", "pulse",
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            info = probe(mp4)
            codecs = {s["codec_type"]: s["codec_name"] for s in info["streams"]}
            self.assertEqual(codecs.get("audio"), "aac")

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_backward_compatible_default(self):
        # Phase 0 behavior must be untouched: no audio stream by default.
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "d.mp4"
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", str(mp4), "--scale", "180", "--max-frames", "24",
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            info = probe(mp4)
            types = {s["codec_type"] for s in info["streams"]}
            self.assertEqual(types, {"video"})

    def test_dry_run_includes_new_options(self):
        proc = run_cli(
            "render-preview", str(SPECS["cinema-lab"]),
            "--out", "/tmp/never-p05.mp4", "--dry-run",
            "--interpolation", "smooth", "--crf", "28", "--overlay-hud",
            "--audio-bed", "ambient", "--gif-out", "/tmp/never-p05.gif",
        )
        self.assertEqual(proc.returncode, 0, out(proc))
        plan = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(plan["interpolation"], "smooth")
        self.assertEqual(plan["crf"], 28)
        self.assertTrue(plan["overlayHud"])
        self.assertEqual(plan["audioBed"], "ambient")
        self.assertEqual(plan["gifOut"], "/tmp/never-p05.gif")
        self.assertEqual(plan["frames"], 96)
        self.assertFalse(Path("/tmp/never-p05.mp4").exists())

    def test_strict_new_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "x.mp4"
            for bad_interp in ("catmull", "SMOOTH", ""):
                proc = run_cli(
                    "render-preview", str(SPECS["cinema-lab"]),
                    "--out", str(mp4), "--interpolation", bad_interp, "--dry-run",
                )
                self.assertEqual(proc.returncode, 1, bad_interp)
                self.assertIn("invalid --interpolation", err(proc))
            for bad_crf in ("13", "36", "abc", "9" * 5000, "٢٣", "-1", "23.5"):
                proc = run_cli(
                    "render-preview", str(SPECS["cinema-lab"]),
                    "--out", str(mp4), "--crf", bad_crf, "--dry-run",
                )
                self.assertEqual(proc.returncode, 1, bad_crf)
                self.assertIn("invalid --crf", err(proc))
                self.assertNotIn("Traceback", out(proc))
            for bad_bed in ("loud", "None", ""):
                proc = run_cli(
                    "render-preview", str(SPECS["cinema-lab"]),
                    "--out", str(mp4), "--audio-bed", bad_bed, "--dry-run",
                )
                self.assertEqual(proc.returncode, 1, bad_bed)
                self.assertIn("invalid --audio-bed", err(proc))

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_gif_symlink_mode_relative(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "real.gif"
            target.write_bytes(b"OLD")
            os.chmod(target, 0o640)
            lnk = Path(tmp) / "link.gif"
            lnk.symlink_to(target)
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", "rel.mp4", "--scale", "120", "--max-frames", "12",
                "--gif-out", str(lnk), cwd=tmp,
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            self.assertTrue(lnk.is_symlink())
            self.assertEqual(lnk.readlink(), target)
            self.assertTrue(target.read_bytes().startswith(b"GIF8"))
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
            self.assertTrue((Path(tmp) / "rel.mp4").exists())
            self.assertEqual(len(list(Path(tmp).glob("*.tmp*"))), 0)

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_no_tmp_leaks(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", str(Path(tmp) / "z.mp4"), "--scale", "120",
                "--max-frames", "12", "--gif-out", str(Path(tmp) / "z.gif"),
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            leftovers = [p.name for p in Path(tmp).iterdir() if p.name not in ("z.mp4", "z.gif")]
            self.assertEqual(leftovers, [])


class TestComposeReel(unittest.TestCase):
    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_cut_reel(self):
        with tempfile.TemporaryDirectory() as tmp:
            reel = Path(tmp) / "reel.mp4"
            proc = run_cli(
                "compose-reel", str(SPECS["cinema-lab"]), str(SPECS["twin-studio"]),
                "--out", str(reel), "--scale", "180", "--max-frames-per-clip", "36",
                "--transition", "cut", "--overlay-hud", "--audio-bed", "pulse",
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            info = probe(reel)
            codecs = {s["codec_type"]: s["codec_name"] for s in info["streams"]}
            self.assertEqual(codecs.get("video"), "h264")
            self.assertEqual(codecs.get("audio"), "aac")
            # 36 frames @ 24fps x 2 clips = 3.0s
            self.assertAlmostEqual(float(info["format"]["duration"]), 3.0, delta=0.15)
            # normalized resolution from --scale 180 on first clip (1080x1920): 180x320
            vstream = next(s for s in info["streams"] if s["codec_type"] == "video")
            self.assertEqual((vstream["width"], vstream["height"]), (180, 320))

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_fade_reel_three_clips(self):
        with tempfile.TemporaryDirectory() as tmp:
            arena = sequenced_arena(Path(tmp))
            reel = Path(tmp) / "fade.mp4"
            proc = run_cli(
                "compose-reel",
                str(SPECS["cinema-lab"]), str(SPECS["twin-studio"]), str(arena),
                "--out", str(reel), "--scale", "160", "--max-frames-per-clip", "48",
                "--transition", "fade", "--transition-sec", "0.5",
                "--fps", "24", "--crf", "20", "--audio-bed", "ambient",
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            info = probe(reel)
            codecs = {s["codec_type"]: s["codec_name"] for s in info["streams"]}
            self.assertEqual(codecs.get("video"), "h264")
            self.assertEqual(codecs.get("audio"), "aac")
            # clips: 2.0s + 2.0s + 2.0s with two 0.5s overlaps = 5.0s
            self.assertAlmostEqual(float(info["format"]["duration"]), 5.0, delta=0.2)

    def test_dry_run_plan(self):
        proc = run_cli(
            "compose-reel", str(SPECS["cinema-lab"]), str(SPECS["twin-studio"]),
            "--out", "/tmp/never-reel.mp4", "--dry-run",
            "--fps", "30", "--transition", "fade", "--transition-sec", "1.0",
            "--crf", "25", "--overlay-hud", "--audio-bed", "pulse",
        )
        self.assertEqual(proc.returncode, 0, out(proc))
        plan = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(len(plan["clips"]), 2)
        self.assertEqual(plan["fps"], 30)
        self.assertEqual(plan["transition"], "fade")
        self.assertEqual(plan["transitionSec"], 1.0)
        self.assertEqual(plan["crf"], 25)
        self.assertTrue(plan["overlayHud"])
        self.assertEqual(plan["audioBed"], "pulse")
        self.assertEqual(plan["resolution"], [270, 480])  # 480p-class default, first clip aspect
        self.assertFalse(Path("/tmp/never-reel.mp4").exists())

    def test_requires_two_specs(self):
        proc = run_cli(
            "compose-reel", str(SPECS["cinema-lab"]),
            "--out", "/tmp/never-one.mp4",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("at least 2", err(proc))
        self.assertNotIn("Traceback", out(proc))

    def test_requires_sequencer(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli(
                "compose-reel", str(SPECS["cinema-lab"]), str(SPECS["game-forge"]),
                "--out", str(Path(tmp) / "r.mp4"), "--dry-run",
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("sequencer", err(proc))

    def test_strict_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = [
                "compose-reel", str(SPECS["cinema-lab"]), str(SPECS["twin-studio"]),
                "--out", str(Path(tmp) / "r.mp4"), "--dry-run",
            ]
            for flag, bads in (
                ("--fps", ("11", "61", "abc", "9" * 5000, "٢٤", "24.0")),
                ("--max-frames-per-clip", ("1", "1801", "0", "abc")),
                ("--transition", ("wipe", "FADE", "")),
                ("--transition-sec", ("0.1", "2.1", "abc", "99", "٠.٥")),
                ("--crf", ("13", "36", "abc")),
                ("--audio-bed", ("loud", "")),
            ):
                for bad in bads:
                    proc = run_cli(*base, flag, bad)
                    self.assertEqual(proc.returncode, 1, f"{flag} {bad!r}")
                    self.assertIn("ERROR:", err(proc))
                    self.assertNotIn("Traceback", out(proc))

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_symlink_relative_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "real.mp4"
            target.write_bytes(b"OLD")
            os.chmod(target, 0o640)
            lnk = Path(tmp) / "link.mp4"
            lnk.symlink_to(target)
            proc = run_cli(
                "compose-reel", str(SPECS["cinema-lab"]), str(SPECS["twin-studio"]),
                "--out", str(lnk), "--scale", "120", "--max-frames-per-clip", "12",
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            self.assertTrue(lnk.is_symlink())
            self.assertEqual(lnk.readlink(), target)
            data = target.read_bytes()
            self.assertEqual(data[4:8], b"ftyp")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
            self.assertEqual(len(list(Path(tmp).glob("*.tmp*"))), 0)

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_relative_out_nested(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli(
                "compose-reel", str(SPECS["cinema-lab"]), str(SPECS["twin-studio"]),
                "--out", "sub/dir/reel.mp4", "--scale", "120",
                "--max-frames-per-clip", "12", cwd=tmp,
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            mp4 = Path(tmp) / "sub" / "dir" / "reel.mp4"
            self.assertTrue(mp4.exists())
            self.assertEqual(mp4.read_bytes()[4:8], b"ftyp")

    def test_surrogate_out_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli(
                "compose-reel", str(SPECS["cinema-lab"]), str(SPECS["twin-studio"]),
                "--out", "r\udcffeel.mp4", "--dry-run", cwd=tmp,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("ERROR:", err(proc))
            self.assertNotIn("Traceback", out(proc))
            self.assertEqual(list(Path(tmp).iterdir()), [])


class TestPhase05Fuzz(unittest.TestCase):
    def assert_clean(self, proc):
        text = out(proc)
        self.assertNotIn("Traceback", text)
        self.assertIn("ERROR:", text)

    def test_blender_script_bad_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad_out in ("~nosuchuser_zz/b.py", "/dev/zero", "b\udcff.py", tmp):
                proc = run_cli(
                    "blender-script", str(SPECS["game-forge"]), "--out", bad_out, cwd=tmp
                )
                self.assertEqual(proc.returncode, 1, bad_out)
                self.assert_clean(proc)

    def test_compose_reel_hostile_specs(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = write_spec(Path(tmp), lambda s: s.__setitem__("entities", []))
            proc = run_cli(
                "compose-reel", str(p), str(SPECS["cinema-lab"]),
                "--out", str(Path(tmp) / "r.mp4"), "--dry-run",
            )
            self.assertEqual(proc.returncode, 1)
            self.assert_clean(proc)

    def test_compose_reel_garbage_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "garbage.scene.json"
            p.write_bytes(b"\xff\xfe not json at all")
            proc = run_cli(
                "compose-reel", str(p), str(SPECS["cinema-lab"]),
                "--out", str(Path(tmp) / "r.mp4"), "--dry-run",
            )
            self.assertEqual(proc.returncode, 1)
            self.assert_clean(proc)

    def test_blender_mcp_plan_bad_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = write_spec(Path(tmp), lambda s: s.__setitem__("track", "nope"))
            proc = run_cli("blender-mcp-plan", str(p), "--json")
            self.assertEqual(proc.returncode, 1)
            self.assert_clean(proc)

    def test_render_preview_gif_surrogate(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", str(Path(tmp) / "x.mp4"), "--scale", "120",
                "--max-frames", "12", "--gif-out", "g\udcff.gif",
                cwd=tmp,
            )
            self.assertEqual(proc.returncode, 1)
            self.assert_clean(proc)


if __name__ == "__main__":
    unittest.main()