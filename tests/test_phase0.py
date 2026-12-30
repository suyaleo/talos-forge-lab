"""Phase 0 behavioral tests for forge_ctl and the three track sample specs."""

import json
import os
import shutil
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


def run_cli(*args, cwd=None, env_extra=None):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8:strict"
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(FORGE), *args],
        capture_output=True,
        cwd=str(cwd) if cwd else None,
        env=env,
        timeout=300,
    )
    return proc


def out(proc):
    return proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")


def load_valid_spec():
    with open(SPECS["game-forge"], encoding="utf-8") as fh:
        return json.load(fh)


def write_spec(tmp: Path, mutate, name="mutant.scene.json"):
    spec = load_valid_spec()
    mutate(spec)
    path = tmp / name
    path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    return path


class TestValidate(unittest.TestCase):
    def test_all_track_specs_pass(self):
        proc = run_cli("validate", "--all")
        self.assertEqual(proc.returncode, 0, out(proc))
        self.assertNotIn("Traceback", out(proc))
        self.assertNotIn("FAIL", out(proc))

    def test_individual_specs_pass(self):
        proc = run_cli("validate", *[str(p) for p in SPECS.values()])
        self.assertEqual(proc.returncode, 0, out(proc))

    def test_json_report(self):
        proc = run_cli("validate", "--all", "--json")
        self.assertEqual(proc.returncode, 0, out(proc))
        report = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(len(report["results"]), 3)
        self.assertTrue(all(r["valid"] for r in report["results"]))

    def _expect_fail(self, tmp, mutate, name="mutant.scene.json"):
        path = write_spec(tmp, mutate, name)
        proc = run_cli("validate", str(path))
        self.assertEqual(proc.returncode, 1, out(proc))
        self.assertIn("ERROR:", proc.stderr.decode("utf-8", "replace") + out(proc) or "ERROR:")
        self.assertNotIn("Traceback", out(proc))
        return proc

    def test_bad_enum_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = write_spec(Path(tmp), lambda s: s["entities"][0].__setitem__("kind", "spaceship"))
            proc = run_cli("validate", str(p))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("kind", out(proc))

    def test_additional_properties_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = write_spec(Path(tmp), lambda s: s.__setitem__("extraKey", 1))
            self.assertEqual(run_cli("validate", str(p)).returncode, 1)

    def test_nan_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nan.scene.json"
            spec = load_valid_spec()
            spec["entities"][0]["position"] = [0.0, float("nan"), 0.0]
            path.write_text(json.dumps(spec), encoding="utf-8")  # emits bare NaN
            proc = run_cli("validate", str(path))
            self.assertEqual(proc.returncode, 1)
            self.assertNotIn("Traceback", out(proc))

    def test_reversed_keyframes_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_path = SPECS["cinema-lab"]
            with open(spec_path, encoding="utf-8") as fh:
                spec = json.load(fh)
            spec["sequencer"]["keyframes"].reverse()
            path = Path(tmp) / "rev.scene.json"
            path.write_text(json.dumps(spec), encoding="utf-8")
            proc = run_cli("validate", str(path))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("increasing", out(proc))

    def test_duplicate_entity_name_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = write_spec(Path(tmp), lambda s: s["entities"].append(dict(s["entities"][0])))
            self.assertEqual(run_cli("validate", str(p)).returncode, 1)

    def test_duplicate_assertion_id_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:

            def mutate(s):
                s["playtestAssertions"].append(dict(s["playtestAssertions"][0]))

            p = write_spec(Path(tmp), mutate)
            proc = run_cli("validate", str(p))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("duplicate assertion id", out(proc))

    def test_dotdot_assetpath_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:

            def mutate(s):
                s["entities"][0]["kind"] = "gltf"
                s["entities"][0]["assetPath"] = "../../../etc/passwd"

            p = write_spec(Path(tmp), mutate)
            proc = run_cli("validate", str(p))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("..", out(proc))

    def test_bad_version_and_id_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = write_spec(Path(tmp), lambda s: (s.__setitem__("version", "2.0"), s.__setitem__("id", "BAD ID!")))
            self.assertEqual(run_cli("validate", str(p)).returncode, 1)

    def test_no_args_is_error(self):
        proc = run_cli("validate")
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("Traceback", out(proc))


class TestPreview(unittest.TestCase):
    def test_offline_html_generated(self):
        with tempfile.TemporaryDirectory() as tmp:
            html_path = Path(tmp) / "preview.html"
            proc = run_cli("preview", str(SPECS["twin-studio"]), "--out", str(html_path))
            self.assertEqual(proc.returncode, 0, out(proc))
            self.assertTrue(html_path.exists())
            html = html_path.read_text(encoding="utf-8")
            self.assertIn("<canvas", html)
            self.assertNotIn("cdn", html.lower())
            self.assertNotIn("http://", html)
            self.assertNotIn("https://", html.replace("https://json-schema.org", ""))
            self.assertIn("poi-entry", html)

    def test_script_tag_xss_escaped(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = '</script><script>alert("pwned")</script>'

            def mutate(s):
                s["title"] = "evil" + payload + "end"

            spec_path = write_spec(Path(tmp), mutate)
            html_path = Path(tmp) / "xss.html"
            proc = run_cli("preview", str(spec_path), "--out", str(html_path))
            self.assertEqual(proc.returncode, 0, out(proc))
            html = html_path.read_text(encoding="utf-8")
            self.assertNotIn('</script><script>alert("pwned")</script>', html)
            self.assertIn("\\u003c/script\\u003e", html)
            self.assertIn("\\u003cscript\\u003e", html)
            # exactly two real script open/close pairs: our JS block only
            self.assertEqual(html.count("<script>"), 1)
            self.assertEqual(html.count("</script>"), 1)

    def test_invalid_spec_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = write_spec(Path(tmp), lambda s: s.__setitem__("version", "0.9"))
            html_path = Path(tmp) / "bad.html"
            proc = run_cli("preview", str(p), "--out", str(html_path))
            self.assertEqual(proc.returncode, 1)
            self.assertFalse(html_path.exists())

    def test_directory_output_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli("preview", str(SPECS["game-forge"]), "--out", tmp)
            self.assertEqual(proc.returncode, 1)
            self.assertNotIn("Traceback", out(proc))


class TestRenderPreview(unittest.TestCase):
    def test_dry_run_plan(self):
        proc = run_cli(
            "render-preview", str(SPECS["cinema-lab"]),
            "--out", "/tmp/never-created.mp4", "--dry-run",
        )
        self.assertEqual(proc.returncode, 0, out(proc))
        plan = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(plan["frames"], 96)  # 4s * 24fps
        self.assertEqual(plan["fps"], 24)
        self.assertEqual(plan["resolution"], [270, 480])  # 1080x1920 aspect, width capped 480
        self.assertFalse(Path("/tmp/never-created.mp4").exists())

    def test_real_mp4_render(self):
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg not installed")
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "teaser.mp4"
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", str(mp4), "--scale", "180", "--max-frames", "24",
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            self.assertTrue(mp4.exists())
            self.assertGreater(mp4.stat().st_size, 0)
            head = mp4.read_bytes()[:12]
            self.assertEqual(head[4:8], b"ftyp")
            self.assertEqual(len(list(Path(tmp).glob("*.ppm"))), 0)  # temp frames cleaned

    def test_render_without_sequencer_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = write_spec(Path(tmp), lambda s: s.pop("sequencer", None))
            proc = run_cli("render-preview", str(p), "--out", str(Path(tmp) / "o.mp4"))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("sequencer", out(proc))
            self.assertNotIn("Traceback", out(proc))


class TestCompileTalosStub(unittest.TestCase):
    def test_deterministic_bytes(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            for d in (a, b):
                proc = run_cli("compile-talos-stub", str(SPECS["game-forge"]), "--out", d)
                self.assertEqual(proc.returncode, 0, out(proc))
            for name in ("arena-dash.talos", "arena-dash.controller.ts"):
                ba = (Path(a) / name).read_bytes()
                bb = (Path(b) / name).read_bytes()
                self.assertEqual(ba, bb, f"{name} not byte-identical")
                self.assertGreater(len(ba), 0)
            ir = (Path(a) / "arena-dash.talos").read_text(encoding="utf-8")
            self.assertIn('scene "arena-dash"', ir)
            self.assertIn('assertion "reach-goal"', ir)
            self.assertNotIn("202", ir.splitlines()[1])  # no timestamp leakage in header

    def test_file_output_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "custom.talos"
            proc = run_cli("compile-talos-stub", str(SPECS["cinema-lab"]), "--out", str(target))
            self.assertEqual(proc.returncode, 0, out(proc))
            self.assertTrue(target.exists())
            self.assertTrue((Path(tmp) / "custom.controller.ts").exists())


class TestAdversarialFuzz(unittest.TestCase):
    """Every hostile input must produce exit != 0 (or 0) with zero tracebacks."""

    def assert_no_traceback(self, proc):
        text = out(proc)
        self.assertNotIn("Traceback", text)
        self.assertIn("ERROR:", text)

    def test_tilde_nosuchuser(self):
        proc = run_cli("validate", "~nosuchuser/scene.json")
        self.assertEqual(proc.returncode, 1)
        self.assert_no_traceback(proc)

    def test_dev_zero(self):
        proc = run_cli("validate", "/dev/zero")
        self.assertEqual(proc.returncode, 1)
        self.assert_no_traceback(proc)

    def test_non_utf8_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bin.scene.json"
            p.write_bytes(b'{"version": "1.0", "\xff\xfe corrupt')
            proc = run_cli("validate", str(p))
            self.assertEqual(proc.returncode, 1)
            self.assert_no_traceback(proc)

    def test_huge_integer(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "big.scene.json"
            spec = load_valid_spec()
            spec_txt = json.dumps(spec)
            spec_txt = spec_txt.replace(
                '"position": [0, -0.25, 0]',
                '"position": [' + "9" * 5000 + ", 0, 0]",
                1,
            )
            p.write_text(spec_txt, encoding="utf-8")
            proc = run_cli("validate", str(p))
            self.assertEqual(proc.returncode, 1)
            self.assert_no_traceback(proc)

    def test_deep_nesting(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "deep.scene.json"
            p.write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
            proc = run_cli("validate", str(p))
            self.assertEqual(proc.returncode, 1)
            self.assert_no_traceback(proc)

    def test_lone_surrogate(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "surr.scene.json"
            spec = load_valid_spec()
            spec["title"] = "bad \ud800 title"
            p.write_text(json.dumps(spec), encoding="utf-8")  # ensure_ascii escapes \ud800
            proc = run_cli("validate", str(p))
            self.assertEqual(proc.returncode, 1)
            self.assert_no_traceback(proc)

    def test_directory_as_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli("validate", tmp)
            self.assertEqual(proc.returncode, 1)
            self.assert_no_traceback(proc)

    def test_garbage_args(self):
        proc = run_cli("--totally-bogus-flag")
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("Traceback", out(proc))

    def test_preview_lone_surrogate_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "surr.scene.json"
            spec = load_valid_spec()
            spec["title"] = "\ud800\ud800\ud800"
            p.write_text(json.dumps(spec), encoding="utf-8")
            proc = run_cli("preview", str(p), "--out", str(Path(tmp) / "o.html"))
            self.assertEqual(proc.returncode, 1)
            self.assert_no_traceback(proc)


if __name__ == "__main__":
    unittest.main()