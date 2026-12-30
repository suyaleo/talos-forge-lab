"""Phase 0 behavioral tests for forge_ctl and the three track sample specs."""

import json
import os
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


def expect_rejected(test, mutate, keywords, name="mutant.scene.json"):
    """validate a mutated spec: exit 1, ERROR: on stderr, no traceback, keyword present."""
    with tempfile.TemporaryDirectory() as tmp:
        path = write_spec(Path(tmp), mutate, name)
        proc = run_cli("validate", str(path))
    test.assertEqual(proc.returncode, 1, out(proc))
    stderr = err(proc)
    test.assertIn("ERROR:", stderr)
    test.assertNotIn("Traceback", out(proc))
    for kw in keywords:
        test.assertIn(kw, stderr)
    return proc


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

    def test_bad_enum_rejected(self):
        expect_rejected(
            self,
            lambda s: s["entities"][0].__setitem__("kind", "spaceship"),
            ["kind"],
        )

    def test_additional_properties_rejected(self):
        expect_rejected(
            self,
            lambda s: s.__setitem__("extraKey", 1),
            ["unexpected top-level key", "additionalProperties"],
        )

    def test_nan_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nan.scene.json"
            spec = load_valid_spec()
            spec["entities"][0]["position"] = [0.0, float("nan"), 0.0]
            path.write_text(json.dumps(spec), encoding="utf-8")  # emits bare NaN
            proc = run_cli("validate", str(path))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("ERROR:", err(proc))
            self.assertIn("finite", err(proc))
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
            self.assertIn("ERROR:", err(proc))
            self.assertIn("increasing", err(proc))
            self.assertNotIn("Traceback", out(proc))

    def test_duplicate_entity_name_rejected(self):
        expect_rejected(
            self,
            lambda s: s["entities"].append(dict(s["entities"][0])),
            ["duplicate entity name"],
        )

    def test_duplicate_assertion_id_rejected(self):
        def mutate(s):
            s["playtestAssertions"].append(dict(s["playtestAssertions"][0]))

        expect_rejected(self, mutate, ["duplicate assertion id"])

    def test_dotdot_assetpath_rejected(self):
        def mutate(s):
            s["entities"][0]["kind"] = "gltf"
            s["entities"][0]["assetPath"] = "../../../etc/passwd"

        expect_rejected(self, mutate, ["..", "traversal"])

    def test_absolute_assetpath_rejected(self):
        def mutate(s):
            s["entities"][0]["kind"] = "gltf"
            s["entities"][0]["assetPath"] = "/etc/passwd"

        expect_rejected(self, mutate, ["absolute path"])

    def test_windows_drive_assetpath_rejected(self):
        def mutate(s):
            s["entities"][0]["kind"] = "gltf"
            s["entities"][0]["assetPath"] = "C:\\Windows\\system32"

        expect_rejected(self, mutate, ["absolute path"])

    def test_duplicate_json_key_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "dup.scene.json"
            spec = load_valid_spec()
            txt = json.dumps(spec, indent=2)
            txt = txt.replace('"version": "1.0",', '"version": "1.0", "version": "1.0",', 1)
            p.write_text(txt, encoding="utf-8")
            proc = run_cli("validate", str(p))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("ERROR:", err(proc))
            self.assertIn("duplicate JSON key", err(proc))
            self.assertNotIn("Traceback", out(proc))

    def test_bad_version_and_id_rejected(self):
        expect_rejected(
            self,
            lambda s: (s.__setitem__("version", "2.0"), s.__setitem__("id", "BAD ID!")),
            ["version", "id"],
        )

    def test_nonpositive_scale_rejected(self):
        for bad in ([0, 1, 1], [-1, 1, 1]):
            expect_rejected(
                self,
                lambda s, b=bad: s["entities"][0].__setitem__("scale", b),
                ["positive"],
            )

    def test_bad_color_rejected(self):
        expect_rejected(
            self,
            lambda s: s["entities"][0].__setitem__("color", "#GGGGGG"),
            ["RRGGBB"],
        )

    def test_primitive_missing_shape_rejected(self):
        expect_rejected(
            self,
            lambda s: s["entities"][0].pop("shape"),
            ["shape"],
        )

    def test_gltf_missing_assetpath_rejected(self):
        expect_rejected(
            self,
            lambda s: s["entities"][0].__setitem__("kind", "gltf"),
            ["assetPath"],
        )

    def test_timeoutsec_out_of_range_rejected(self):
        for bad in (0, 301):
            expect_rejected(
                self,
                lambda s, b=bad: s["playtestAssertions"][0].__setitem__("timeoutSec", b),
                ["timeoutSec"],
            )

    def test_keyframe_t_beyond_duration_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(SPECS["cinema-lab"], encoding="utf-8") as fh:
                spec = json.load(fh)
            spec["sequencer"]["keyframes"][-1]["t"] = 5  # durationSec is 4
            path = Path(tmp) / "late.scene.json"
            path.write_text(json.dumps(spec), encoding="utf-8")
            proc = run_cli("validate", str(path))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("ERROR:", err(proc))
            self.assertIn("exceeds durationSec", err(proc))
            self.assertNotIn("Traceback", out(proc))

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
            self.assertIn("ERROR:", err(proc))
            self.assertFalse(html_path.exists())

    def test_directory_output_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli("preview", str(SPECS["game-forge"]), "--out", tmp)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("ERROR:", err(proc))
            self.assertNotIn("Traceback", out(proc))

    def test_symlink_output_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "out.html"
            target.write_text("OLD", encoding="utf-8")
            os.chmod(target, 0o640)
            lnk = Path(tmp) / "lnk"
            lnk.symlink_to(target)
            proc = run_cli("preview", str(SPECS["twin-studio"]), "--out", str(lnk))
            self.assertEqual(proc.returncode, 0, out(proc))
            self.assertTrue(lnk.is_symlink())
            self.assertEqual(lnk.readlink(), target)
            html = target.read_text(encoding="utf-8")
            self.assertIn("<canvas", html)
            self.assertNotEqual(target.read_text(encoding="utf-8"), "OLD")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)

    def test_surrogate_out_rejected_no_file_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_out = "o\udcffh.html"
            proc = run_cli("preview", str(SPECS["game-forge"]), "--out", bad_out, cwd=tmp)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("ERROR:", err(proc))
            self.assertNotIn("Traceback", out(proc))
            # nothing at all written to disk, not even a tmp file
            self.assertEqual(list(Path(tmp).iterdir()), [])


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
        self.assertEqual(plan["resolution"], [270, 480])  # 1080x1920 portrait default: height capped 480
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

    def test_relative_out_creates_file_in_cwd(self):
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg not installed")
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", "fresh.mp4", "--scale", "180", "--max-frames", "24",
                cwd=tmp,
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            mp4 = Path(tmp) / "fresh.mp4"
            self.assertTrue(mp4.exists())
            self.assertGreater(mp4.stat().st_size, 0)
            self.assertEqual(mp4.read_bytes()[4:8], b"ftyp")

    def test_relative_out_overwrites_existing_file(self):
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg not installed")
        with tempfile.TemporaryDirectory() as tmp:
            old = Path(tmp) / "out.mp4"
            old.write_bytes(b"OLD" * 100)
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", "out.mp4", "--scale", "180", "--max-frames", "24",
                cwd=tmp,
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            data = old.read_bytes()
            self.assertEqual(data[4:8], b"ftyp")
            self.assertGreater(len(data), 400)

    def test_relative_nested_out_creates_parents(self):
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg not installed")
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", "sub/dir/out.mp4", "--scale", "180", "--max-frames", "24",
                cwd=tmp,
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            mp4 = Path(tmp) / "sub" / "dir" / "out.mp4"
            self.assertTrue(mp4.exists())
            self.assertGreater(mp4.stat().st_size, 0)
            self.assertEqual(mp4.read_bytes()[4:8], b"ftyp")

    def test_scale_strict_parsing(self):
        for bad in ("8000", "99999999999", "abc", "9" * 5000, "1_0", "٤٨٠", "15"):
            with tempfile.TemporaryDirectory() as tmp:
                proc = run_cli(
                    "render-preview", str(SPECS["cinema-lab"]),
                    "--out", str(Path(tmp) / "x.mp4"),
                    "--scale", bad, "--dry-run",
                )
                self.assertEqual(proc.returncode, 1, f"--scale {bad!r}: {out(proc)}")
                text = out(proc)
                self.assertNotIn("ValueError", text)
                self.assertNotIn("Traceback", text)
                self.assertIn("ERROR:", err(proc))
                self.assertIn("invalid --scale", err(proc))

    def test_max_frames_strict_parsing(self):
        for bad in ("0", "3601", "abc", "-5", "1_0", "99999999999"):
            with tempfile.TemporaryDirectory() as tmp:
                proc = run_cli(
                    "render-preview", str(SPECS["cinema-lab"]),
                    "--out", str(Path(tmp) / "x.mp4"),
                    "--max-frames", bad, "--dry-run",
                )
                self.assertEqual(proc.returncode, 1, f"--max-frames {bad!r}: {out(proc)}")
                text = out(proc)
                self.assertNotIn("ValueError", text)
                self.assertNotIn("Traceback", text)
                self.assertIn("ERROR:", err(proc))
                self.assertIn("invalid --max-frames", err(proc))

    def test_symlink_output_preserved(self):
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg not installed")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "out.mp4"
            target.write_bytes(b"OLD")
            os.chmod(target, 0o640)
            lnk = Path(tmp) / "lnk"
            lnk.symlink_to(target)
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", str(lnk), "--scale", "180", "--max-frames", "24",
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            self.assertTrue(lnk.is_symlink())
            self.assertEqual(lnk.readlink(), target)
            data = target.read_bytes()
            self.assertEqual(data[4:8], b"ftyp")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
            self.assertEqual(len(list(Path(tmp).glob("*.tmp*"))), 0)  # no tmp leftovers

    def test_render_without_sequencer_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = write_spec(Path(tmp), lambda s: s.pop("sequencer", None))
            proc = run_cli("render-preview", str(p), "--out", str(Path(tmp) / "o.mp4"))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("sequencer", err(proc))
            self.assertIn("ERROR:", err(proc))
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

    def test_symlink_output_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "custom.talos"
            target.write_text("OLD", encoding="utf-8")
            os.chmod(target, 0o640)
            lnk = Path(tmp) / "lnk"
            lnk.symlink_to(target)
            proc = run_cli("compile-talos-stub", str(SPECS["cinema-lab"]), "--out", str(lnk))
            self.assertEqual(proc.returncode, 0, out(proc))
            self.assertTrue(lnk.is_symlink())
            self.assertEqual(lnk.readlink(), target)
            ir = target.read_text(encoding="utf-8")
            self.assertIn('scene "orbit-teaser"', ir)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)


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

    def test_tilde_nosuchuser_out_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli("preview", str(SPECS["game-forge"]), "--out", "~nosuchuser/o.html", cwd=tmp)
            self.assertEqual(proc.returncode, 1)
            self.assert_no_traceback(proc)
            self.assertEqual(list(Path(tmp).iterdir()), [])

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


class TestRound2Regressions(unittest.TestCase):
    def test_scale_whx_bounds_enforced(self):
        for bad in ("99999x99999", "0x0", "1x1", "15x16", "16x2000", "30000x30000"):
            for dry in (True, False):
                with tempfile.TemporaryDirectory() as tmp:
                    args = [
                        "render-preview", str(SPECS["cinema-lab"]),
                        "--out", str(Path(tmp) / "x.mp4"), "--scale", bad,
                    ]
                    if dry:
                        args.append("--dry-run")
                    proc = run_cli(*args)
                    self.assertEqual(proc.returncode, 1, f"--scale {bad!r} dry={dry}: {out(proc)}")
                    self.assertIn("ERROR:", err(proc))
                    self.assertIn("invalid --scale", err(proc))
                    self.assertNotIn("Traceback", out(proc))
        proc = run_cli(
            "render-preview", str(SPECS["cinema-lab"]),
            "--out", "/tmp/never-created-whx.mp4", "--scale", "320x240", "--dry-run",
        )
        self.assertEqual(proc.returncode, 0, out(proc))
        plan = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(plan["resolution"], [320, 240])

    def test_compile_dir_inner_symlink_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t2 = root / "t2"
            t2.write_text("OLD", encoding="utf-8")
            os.chmod(t2, 0o640)
            outd = root / "outd"
            outd.mkdir()
            link = outd / "arena-dash.talos"
            link.symlink_to("../t2")
            proc = run_cli("compile-talos-stub", str(SPECS["game-forge"]), "--out", str(outd))
            self.assertEqual(proc.returncode, 0, out(proc))
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.readlink(), Path("../t2"))
            ir = t2.read_text(encoding="utf-8")
            self.assertIn('scene "arena-dash"', ir)
            self.assertNotEqual(ir, "OLD")
            self.assertEqual(stat.S_IMODE(t2.stat().st_mode), 0o640)
            self.assertTrue((outd / "arena-dash.controller.ts").exists())

    def test_compile_single_file_symlink_extensionless_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t3 = root / "t3"
            t3.write_text("OLD", encoding="utf-8")
            os.chmod(t3, 0o640)
            lnk = root / "x.talos"
            lnk.symlink_to(t3)
            proc = run_cli("compile-talos-stub", str(SPECS["cinema-lab"]), "--out", str(lnk))
            self.assertEqual(proc.returncode, 0, out(proc))
            self.assertTrue(lnk.is_symlink())
            self.assertEqual(lnk.readlink(), t3)
            ir = t3.read_text(encoding="utf-8")
            self.assertIn('scene "orbit-teaser"', ir)
            self.assertNotEqual(ir, "OLD")
            self.assertEqual(stat.S_IMODE(t3.stat().st_mode), 0o640)

    def test_compile_out_existing_plain_file_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plainfile"
            plain.write_text("X", encoding="utf-8")
            proc = run_cli("compile-talos-stub", str(SPECS["game-forge"]), "--out", str(plain))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("ERROR:", err(proc))
            self.assertIn("not a directory", err(proc))
            self.assertNotIn("FileExistsError", out(proc))
            self.assertNotIn("Traceback", out(proc))


if __name__ == "__main__":
    unittest.main()