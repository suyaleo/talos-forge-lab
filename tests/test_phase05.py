"""Phase 0.5 behavioral tests: upgraded preview, Blender bpy bridge, FFmpeg reel.

Covers: offline HTML studio previewer (single-script inline SCENE, node --check,
XSS, teleport/inspector/free-fly/wireframe/grid markers, node DOM-shim camMode
behavior), deterministic blender-script (ast.parse + compile + code-injection +
sha256 determinism + Y-up->Z-up conversion + KIND_COLORS fallback + byte count),
blender-mcp-plan JSON, render-preview upgrades (smooth interpolation, crf,
5x7 HUD font/pixels, AAC audio bed, palettegen/paletteuse GIF, temp cleanup on
--gif-out failure), compose-reel (cut/fade, ffprobe verification, strict
--scale bounds), strict flag parsing, adversarial fuzzing,
symlink/relative/mode preservation.
"""

import ast
import hashlib
import json
import math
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
    # Single-script design: exactly one real <script>...</script> pair holds
    # "use strict"; + the inlined SCENE literal + the whole preview JS.
    m = re.search(r"<script>(.*?)</script>", html, re.S)
    assert m, "no JS block found in preview HTML"
    return m.group(1)


def extract_scene_literal(js: str) -> dict:
    # SCENE is inlined as a one-line JS object literal (json.dumps output with
    # < > escaped), terminated by "};\n" before the preview JS body.
    m = re.search(r"const SCENE=(\{.*?\});\n", js, re.S)
    assert m, "no inlined SCENE literal found in preview JS"
    return json.loads(m.group(1))


def node_check(js_text: str):
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "check.js"
        p.write_text(js_text, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(p)], capture_output=True, timeout=60)
        return proc.returncode == 0, proc.stderr.decode("utf-8", "replace")


# Minimal DOM shim: runs the real generated preview JS under node and reports
# observable behavior through window.__FORGE_STATE__ (the headless state bridge
# embedded in PREVIEW_JS) plus the stub element tree.
DOM_SHIM_JS = r""""use strict";
const fs = require("fs");
const vm = require("vm");
const js = fs.readFileSync(process.argv[2], "utf8");

function makeEl(id) {
  const el = {
    id,
    children: [],
    style: {},
    dataset: {},
    textContent: "",
    className: "",
    value: "0",
    onclick: null,
    onchange: null,
    oninput: null,
    appendChild(c) { this.children.push(c); return c; },
    removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); return c; },
    addEventListener(t, fn) { (this._handlers = this._handlers || {})[t] = fn; },
    dispatch(t, ev) { const f = this._handlers && this._handlers[t]; if (f) f(ev); },
  };
  Object.defineProperty(el, "firstChild", { get() { return this.children[0] || null; } });
  Object.defineProperty(el, "lastChild", { get() { return this.children[this.children.length - 1] || null; } });
  Object.defineProperty(el, "options", { get() { return this.children; } });
  return el;
}

const ctx2d = {
  fillStyle: "", strokeStyle: "", lineWidth: 1, font: "",
  createLinearGradient() { return { addColorStop() {} }; },
  fillRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, closePath() {},
  arc() {}, fill() {}, stroke() {}, fillText() {},
};

const canvas = makeEl("c");
canvas.getContext = () => ctx2d;
canvas.toDataURL = () => "data:image/png;base64,AA==";

const els = { c: canvas };
for (const id of ["tl", "play", "tn", "interp", "loopbtn", "gridbtn", "axesbtn", "wirebtn", "pathbtn", "modebtn", "snapbtn", "kindfilter", "entlist", "inspector", "poi"]) {
  els[id] = makeEl(id);
}

const rafQueue = [];
const listeners = {};
const sandbox = {
  innerWidth: 1280,
  innerHeight: 720,
  document: {
    getElementById: (id) => els[id] || null,
    createElement: (tag) => makeEl(tag),
    createTextNode: (t) => ({ textContent: String(t) }),
    querySelectorAll: () => [],
  },
  addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
  requestAnimationFrame: (fn) => { rafQueue.push(fn); return rafQueue.length; },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(js, sandbox, { filename: "preview.js" });

const S = sandbox.__FORGE_STATE__;
const fire = (t, ev) => { for (const fn of (listeners[t] || [])) fn(ev); };
const res = {};

res.drawIsFunction = typeof sandbox.draw === "function";
res.entListItems = els.entlist.children.length;
res.poiButtons = els.poi.children.length;
res.initialCamMode = S.camMode;

// Orbit drag: mousedown on the canvas pulls a sequencer-driven scene into
// orbit mode; mousemove must actually move the orbit camera.
const orbitBefore = JSON.parse(JSON.stringify(S.orbit));
canvas.dispatch("mousedown", { clientX: 100, clientY: 100 });
fire("mousemove", { clientX: 180, clientY: 130 });
fire("mouseup", {});
res.afterDragCamMode = S.camMode;
res.orbitChanged = JSON.stringify(S.orbit) !== JSON.stringify(orbitBefore);
res.orbitThetaChanged = Math.abs(S.orbit.theta - orbitBefore.theta) > 1e-9;

// Free-fly: F toggles the mode, holding W must move ffpos via the rAF loop.
const ffBefore = S.ffpos.slice();
fire("keydown", { code: "KeyF", key: "f" });
res.afterFCamMode = S.camMode;
const ffAfterF = S.ffpos.slice();
fire("keydown", { code: "KeyW", key: "w" });
let ts = 0;
for (let i = 0; i < 6 && rafQueue.length > 0; i++) {
  const fn = rafQueue.shift();
  ts += 16.7;
  fn(ts);
}
res.afterWCamMode = S.camMode;
res.ffChangedOverall = JSON.stringify(S.ffpos) !== JSON.stringify(ffBefore);
res.ffMovedByW = JSON.stringify(S.ffpos) !== JSON.stringify(ffAfterF);
res.keysHeld = S.keys.slice().sort();
res.modeBtnLabel = els.modebtn.textContent;

// R2 regression: auto-repeat KeyF (holding the key) must not flip camMode.
fire("keydown", { code: "KeyF", key: "f", repeat: true });
fire("keydown", { code: "KeyF", key: "f", repeat: true });
fire("keydown", { code: "KeyF", key: "f", repeat: true });
res.afterRepeatCamMode = S.camMode;

// R2 regression: camera entities must get no solid opaque box primitives.
// (SCENE is a top-level const in the vm script: not a sandbox property.)
const SCENE = vm.runInContext("SCENE", sandbox);
const camEnt = (SCENE.entities || []).find(e => e.kind === "camera");
res.cameraEntFound = !!camEnt;
if (camEnt) {
  const cpr = sandbox.entityPrims(camEnt);
  res.cameraPrimFaces = cpr.f.length;
  res.cameraPrimSpheres = cpr.s.length;
}

process.stdout.write(JSON.stringify(res));
"""


def _extract_blender_helpers(src: str) -> dict:
    """Exec the pure (bpy-free) helpers of a generated Blender script.

    Pulls KIND_COLORS plus hex_rgb/entity_color/yup_pos/yup_scale/yup_rot_rad
    out of the generated source via ast so their real Y-up -> Z-up behavior can
    be unit-tested without Blender.
    """
    tree = ast.parse(src)
    ns = {"math": math, "re": re}
    wanted_funcs = {"hex_rgb", "entity_color", "yup_pos", "yup_scale", "yup_rot_rad"}
    wanted_assigns = {"KIND_COLORS"}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted_funcs:
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<blender-fragment>", "exec"), ns)
        elif isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if any(n in wanted_assigns for n in names):
                exec(compile(ast.Module(body=[node], type_ignores=[]), "<blender-fragment>", "exec"), ns)
    missing = (wanted_funcs | wanted_assigns) - set(ns)
    assert not missing, f"generated script is missing helpers: {sorted(missing)}"
    return ns


def _make_mock_bpy():
    """Lightweight bpy mock: enough of the real API surface for the FULL
    generated blender-script to exec end-to-end (clear_scene, setup_world,
    add_object for every kind/shape, setup_sequencer, setup_render)."""
    import types

    class Input:
        def __init__(self, name=None):
            self.name = name
            self.default_value = None

    class Inputs(list):
        def __getitem__(self, key):
            if isinstance(key, str):
                for it in self:
                    if it.name == key:
                        return it
                raise KeyError(key)
            return list.__getitem__(self, key)

    def _node():
        return types.SimpleNamespace(inputs=Inputs([Input(), Input()]))

    class Node:
        def __init__(self, inputs=None):
            self.inputs = inputs if inputs is not None else _node().inputs

    class Mist:
        use_mist = False
        start = 0.0
        depth = 0.0
        fall_off = ""
        intensity = 0.0

    class World:
        def __init__(self, name):
            self.name = name
            self.use_nodes = False
            self.node_tree = types.SimpleNamespace(nodes={"Background": Node()})
            self.mist_settings = Mist()

    class CameraData:
        def __init__(self, name):
            self.name = name

    class LightData:
        def __init__(self, name, type="POINT"):
            self.name = name
            self.type = type
            self.energy = 0.0
            self.color = (1.0, 1.0, 1.0)

    class Material:
        def __init__(self, name):
            self.name = name
            self.use_nodes = False
            bsdf = Node(Inputs([Input("Base Color"), Input("Roughness")]))
            self.node_tree = types.SimpleNamespace(nodes={"Principled BSDF": bsdf})

    class MeshData:
        def __init__(self):
            self.materials = []

    class Constraint:
        def __init__(self, type=""):
            self.type = type
            self.target = None
            self.track_axis = None
            self.up_axis = None

    class ConstraintList(list):
        def new(self, type=""):
            c = Constraint(type)
            self.append(c)
            return c

    class Obj:
        def __init__(self, name, data=None):
            self.name = name
            self.data = data
            self.location = (0.0, 0.0, 0.0)
            self.rotation_euler = (0.0, 0.0, 0.0)
            self.scale = (1.0, 1.0, 1.0)
            self.constraints = ConstraintList()
            self.keyframe_log = []
            self.custom = {}
            if isinstance(data, CameraData):
                self.type = "CAMERA"
            elif isinstance(data, LightData):
                self.type = "LIGHT"
            elif data is None:
                self.type = "EMPTY"
            else:
                self.type = "MESH"

        def __setitem__(self, k, v):
            self.custom[k] = v

        def __getitem__(self, k):
            return self.custom[k]

        def keyframe_insert(self, data_path, frame):
            self.keyframe_log.append((data_path, frame))

    class Collection(list):
        factory = None

        def new(self, *args, **kwargs):
            obj = self.factory(*args, **kwargs)
            self.append(obj)
            return obj

        def remove(self, item, do_unlink=False):
            list.remove(self, item)

    class Data:
        def __init__(self):
            self.objects = Collection()
            self.objects.factory = lambda name, data=None: Obj(name, data)
            self.meshes = Collection()
            self.meshes.factory = lambda: MeshData()
            self.materials = Collection()
            self.materials.factory = Material
            self.lights = Collection()
            self.lights.factory = lambda name, type="POINT": LightData(name, type)
            self.cameras = Collection()
            self.cameras.factory = CameraData
            self.worlds = Collection()
            self.worlds.factory = World
            self.filepath = ""

    class Render:
        def __init__(self):
            self.fps = 24
            self.resolution_x = 1920
            self.resolution_y = 1080
            self.engine = ""
            self.filepath = ""
            self.image_settings = types.SimpleNamespace(file_format="")

    class Scene:
        def __init__(self):
            self.world = None
            self.camera = None
            self.frame_start = 1
            self.frame_end = 250
            self.render = Render()
            self.cycles = types.SimpleNamespace(samples=0)

    class Ctx:
        def __init__(self):
            self.scene = Scene()
            self.collection = types.SimpleNamespace(
                objects=types.SimpleNamespace(link=lambda o: None)
            )
            self.active_object = None
            self.selected_objects = []

    class Ops:
        def __init__(self, ctx, data):
            self.object = types.SimpleNamespace(select_all=lambda action=None: None)

            def _prim(**kwargs):
                obj = Obj("prim", MeshData())
                obj.location = tuple(kwargs.get("location", (0.0, 0.0, 0.0)))
                data.objects.append(obj)
                ctx.active_object = obj

            self.mesh = types.SimpleNamespace(
                primitive_cube_add=_prim,
                primitive_plane_add=_prim,
                primitive_uv_sphere_add=_prim,
                primitive_cylinder_add=_prim,
            )
            self.import_scene = types.SimpleNamespace(gltf=lambda **kw: None)
            self.render = types.SimpleNamespace(render=lambda **kw: None)
            self.export_scene = types.SimpleNamespace(gltf=lambda **kw: None)

    bpy = types.ModuleType("bpy")
    bpy.data = Data()
    bpy.context = Ctx()
    bpy.ops = Ops(bpy.context, bpy.data)
    return bpy


def _exec_with_mock_bpy(src: str):
    """exec the ENTIRE generated blender script against the mock bpy module."""
    mock = _make_mock_bpy()
    saved = sys.modules.get("bpy")
    sys.modules["bpy"] = mock
    try:
        ns = {"__name__": "__main__"}
        exec(compile(src, "<generated-blender-script>", "exec"), ns)
    finally:
        if saved is None:
            sys.modules.pop("bpy", None)
        else:
            sys.modules["bpy"] = saved
    return mock


@unittest.skipUnless(HAS_NODE, "node not installed")
class TestPreviewBrowserBehavior(unittest.TestCase):
    """R1 defect regression: the preview must actually behave in a browser.

    Runs the real generated JS under node with a minimal DOM shim and checks
    camMode transitions (initial sequencer -> orbit drag, F free-fly + held W
    movement), entity/POI panel population, and the draw() entry point.
    """

    def test_studio_room_cam_modes_and_panels(self):
        with tempfile.TemporaryDirectory() as tmp:
            html_path = Path(tmp) / "studio.html"
            proc = run_cli("preview", str(SPECS["twin-studio"]), "--out", str(html_path))
            self.assertEqual(proc.returncode, 0, out(proc))
            js = extract_js(html_path.read_text(encoding="utf-8"))
            scene = extract_scene_literal(js)

            js_path = Path(tmp) / "preview.js"
            js_path.write_text(js, encoding="utf-8")
            shim_path = Path(tmp) / "shim.js"
            shim_path.write_text(DOM_SHIM_JS, encoding="utf-8")
            proc = subprocess.run(
                ["node", str(shim_path), str(js_path)],
                capture_output=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            res = json.loads(proc.stdout.decode("utf-8"))

            self.assertTrue(res["drawIsFunction"])
            # Entity list and POI/anchor panel populate from the spec.
            self.assertEqual(res["entListItems"], len(scene["entities"]))
            self.assertGreater(res["entListItems"], 0)
            anchor_kinds = {"poi", "spawn", "goal", "camera"}
            expected_anchors = sum(1 for e in scene["entities"] if e["kind"] in anchor_kinds)
            self.assertGreater(expected_anchors, 0)
            self.assertEqual(res["poiButtons"], expected_anchors)
            # studio-room has a sequencer: the initial mode must be 'sequencer'.
            self.assertEqual(res["initialCamMode"], "sequencer")
            # Orbit drag switches to 'orbit' and moves the camera.
            self.assertEqual(res["afterDragCamMode"], "orbit")
            self.assertTrue(res["orbitChanged"])
            self.assertTrue(res["orbitThetaChanged"])
            # F + held W switches to 'freefly' and moves ffpos.
            self.assertEqual(res["afterFCamMode"], "freefly")
            self.assertEqual(res["afterWCamMode"], "freefly")
            self.assertTrue(res["ffChangedOverall"])
            self.assertTrue(res["ffMovedByW"])
            self.assertEqual(res["keysHeld"], ["f", "w"])
            self.assertEqual(res["modeBtnLabel"], "mode: free-fly (F)")

    def test_preview_key_f_repeat_ignored(self):
        # R2 defect regression: OS auto-repeat while holding F used to flip
        # camMode back and forth on every repeat event. After the initial
        # (non-repeat) F toggle to freefly, 3 repeat KeyF events must be
        # ignored and camMode must stay 'freefly'.
        with tempfile.TemporaryDirectory() as tmp:
            html_path = Path(tmp) / "studio.html"
            proc = run_cli("preview", str(SPECS["twin-studio"]), "--out", str(html_path))
            self.assertEqual(proc.returncode, 0, out(proc))
            js = extract_js(html_path.read_text(encoding="utf-8"))
            js_path = Path(tmp) / "preview.js"
            js_path.write_text(js, encoding="utf-8")
            shim_path = Path(tmp) / "shim.js"
            shim_path.write_text(DOM_SHIM_JS, encoding="utf-8")
            proc = subprocess.run(
                ["node", str(shim_path), str(js_path)],
                capture_output=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            res = json.loads(proc.stdout.decode("utf-8"))
            # The shim fires one non-repeat KeyF (-> freefly) then 3 repeats.
            self.assertEqual(res["afterFCamMode"], "freefly")
            self.assertEqual(res["afterRepeatCamMode"], "freefly")


class TestHudFontPhase05(unittest.TestCase):
    """R1 defect regression: the 5x7 HUD font must be a real readable bitmap."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(REPO / "scripts"))
        import forge_ctl as fc

        cls.fc = fc

    def test_every_glyph_is_7_rows_of_5_cols(self):
        font = self.fc.HUD_FONT_5X7
        self.assertGreater(len(font), 0)
        for ch, glyph in font.items():
            self.assertIsInstance(glyph, tuple, f"glyph {ch!r}")
            self.assertEqual(len(glyph), 7, f"glyph {ch!r} must have 7 rows")
            for row in glyph:
                self.assertEqual(len(row), 5, f"glyph {ch!r} rows must be 5 cols")
                self.assertTrue(set(row) <= {"#", "."}, f"glyph {ch!r} has bad chars: {row!r}")

    def test_alnum_glyphs_present_and_distinct(self):
        font = self.fc.HUD_FONT_5X7
        alnum = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        seen = {}
        for ch in alnum:
            self.assertIn(ch, font, f"missing glyph {ch!r}")
            seen[ch] = font[ch]
        self.assertEqual(len(set(seen.values())), len(alnum), "A-Z/0-9 glyphs must be distinct")

    def test_draw_hud_writes_bright_white_pixels(self):
        w, h = 160, 120
        buf = bytearray(w * h * 3)
        self.fc.draw_hud(buf, w, h, ["ARENA 42", "T=1.50S"])
        bright = 0
        banner = 0
        for i in range(0, len(buf), 3):
            r, g, b = buf[i], buf[i + 1], buf[i + 2]
            if r >= 240 and g >= 240 and b >= 240:
                bright += 1
            if (r, g, b) == (18, 22, 30):
                banner += 1
        self.assertGreater(bright, 0, "HUD glyphs must render as bright white pixels")
        self.assertGreater(banner, 0, "HUD banner backdrop must be painted")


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
                "__FORGE_STATE__",    # headless-testable state bridge
            ):
                self.assertIn(marker, html, marker)
            # Clean single-script HTML design (R1 defect: dual SCENE scripts):
            # exactly one <script> open tag pair, no escaped <\/script> remnants.
            self.assertNotIn("<\\/script>", html)
            self.assertEqual(html.count("<script"), 1)
            self.assertEqual(html.count("<script>"), 1)
            self.assertEqual(html.count("</script>"), 1)
            # SCENE is inlined as a JS literal in that same script block.
            data = extract_scene_literal(extract_js(html))
            self.assertEqual(data["id"], "studio-room")
            self.assertIn("sequencer", data)
            # DOM-built UI only: no untrusted innerHTML assignment
            self.assertNotIn("innerHTML", html)

    def test_camera_entity_does_not_occlude_first_frame(self):
        # R2 defect regression: kind=='camera' fell through to the default
        # solid-box branch, plastering an opaque 1m cube over the tour camera
        # and turning frame 0 into uniform gray.
        sys.path.insert(0, str(REPO / "scripts"))
        import forge_ctl as fc

        with open(SPECS["twin-studio"], encoding="utf-8") as fh:
            spec = json.load(fh)
        # Python software renderer at sequencer t=0 (first keyframe).
        kf0 = sorted(spec["sequencer"]["keyframes"], key=lambda k: k["t"])[0]
        buf = fc.render_frame(spec, 160, 120, tuple(kf0["cameraPos"]), tuple(kf0["lookAt"]))
        colors = {tuple(buf[i:i + 3]) for i in range(0, len(buf), 3)}
        self.assertGreater(
            len(colors), 10,
            "frame 0 must show room geometry (walls/floor/desk/monitor), not a solid camera box",
        )
        # Camera entities contribute no primitives at all.
        cam = next(e for e in spec["entities"] if e["kind"] == "camera")
        self.assertEqual(fc._entity_primitives(cam), ([], []))
        # JS previewer: entityPrims must give camera entities no solid faces.
        if not HAS_NODE:
            self.skipTest("node not installed")
        with tempfile.TemporaryDirectory() as tmp:
            html_path = Path(tmp) / "p.html"
            proc = run_cli("preview", str(SPECS["twin-studio"]), "--out", str(html_path))
            self.assertEqual(proc.returncode, 0, out(proc))
            js = extract_js(html_path.read_text(encoding="utf-8"))
            js_path = Path(tmp) / "preview.js"
            js_path.write_text(js, encoding="utf-8")
            shim_path = Path(tmp) / "shim.js"
            shim_path.write_text(DOM_SHIM_JS, encoding="utf-8")
            proc = subprocess.run(
                ["node", str(shim_path), str(js_path)],
                capture_output=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            res = json.loads(proc.stdout.decode("utf-8"))
            self.assertTrue(res["cameraEntFound"])
            self.assertEqual(res["cameraPrimFaces"], 0)
            self.assertEqual(res["cameraPrimSpheres"], 0)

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
            self.assertNotIn("<\\/script>", html)
            self.assertEqual(html.count("<script"), 1)
            self.assertEqual(html.count("<script>"), 1)
            self.assertEqual(html.count("</script>"), 1)
            # The inlined SCENE literal stays parseable despite the payload
            # (_embed_json escapes < > so the payload can never close the tag).
            js = extract_js(html)
            data = extract_scene_literal(js)
            self.assertEqual(data["entities"][0]["tags"][0], payload)
            self.assertEqual(data["title"], "evil" + payload + "end")
            ok, stderr = node_check(js)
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

    def test_yup_conversion_kind_colors_and_fallback(self):
        # R1 defect regression: Blender is Z-up while specs are Y-up. The
        # generated script must convert positions/scales/rotations and fall
        # back to KIND_COLORS when an entity omits a valid hex color.
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "b.py"
            proc = run_cli("blender-script", str(SPECS["twin-studio"]), "--out", str(script))
            self.assertEqual(proc.returncode, 0, out(proc))
            src = script.read_text(encoding="utf-8")
            for marker in ("yup_pos", "yup_scale", "yup_rot_rad", "KIND_COLORS"):
                self.assertIn(marker, src)
            self.assertIn("pos = yup_pos(", src)
            self.assertIn("scl = yup_scale(", src)
            self.assertIn("obj.rotation_euler = yup_rot_rad(rot)", src)

            # Execute the pure helpers extracted from the generated script
            # (no bpy needed) and verify the real Y-up -> Z-up math.
            ns = _extract_blender_helpers(src)
            self.assertEqual(ns["yup_pos"]([1.0, 2.0, 3.0]), (1.0, -3.0, 2.0))
            # plane scale maps to horizontal XY with unit Z (Blender planes
            # lie in XY); other shapes map (sx, sz, sy).
            self.assertEqual(ns["yup_scale"]([2.0, 3.0, 4.0], "plane"), (2.0, 4.0, 1.0))
            self.assertEqual(ns["yup_scale"]([2.0, 3.0, 4.0], "box"), (2.0, 4.0, 3.0))
            rx, ry, rz = ns["yup_rot_rad"]([90.0, 0.0, 90.0])
            self.assertAlmostEqual(rx, math.pi / 2)
            self.assertAlmostEqual(ry, -math.pi / 2)
            self.assertAlmostEqual(rz, 0.0)
            # KIND_COLORS fallback when 'color' is omitted or invalid.
            self.assertEqual(ns["entity_color"]({"kind": "poi"}), ns["KIND_COLORS"]["poi"])
            self.assertEqual(ns["entity_color"]({"kind": "light"}), ns["KIND_COLORS"]["light"])
            self.assertEqual(
                ns["entity_color"]({"kind": "weird"}), (0.67, 0.67, 0.71, 1.0)
            )
            self.assertEqual(
                ns["entity_color"]({"kind": "primitive", "color": "#ff8000"}),
                (1.0, 128 / 255.0, 0.0, 1.0),
            )
            self.assertEqual(
                ns["entity_color"]({"kind": "weird", "color": "orange"}),
                (0.67, 0.67, 0.71, 1.0),
            )

    def test_blender_script_executes_cleanly_with_mock_bpy(self):
        # R2 defect regression: the world-setup block was spliced unindented
        # inside def main(), pushing `world = ...` to module scope (NameError
        # on `scene`) and letting `if density > 0.0:` swallow the entity loop.
        # Exec the ENTIRE generated script against a mock bpy for all three
        # track specs and verify the whole build actually happens.
        for spec_key in ("twin-studio", "cinema-lab", "game-forge"):
            with self.subTest(spec=spec_key), tempfile.TemporaryDirectory() as tmp:
                script = Path(tmp) / "b.py"
                proc = run_cli("blender-script", str(SPECS[spec_key]), "--out", str(script))
                self.assertEqual(proc.returncode, 0, out(proc))
                src = script.read_text(encoding="utf-8")
                bpy = _exec_with_mock_bpy(src)  # raises on any NameError/exception
                scene = bpy.context.scene
                # World setup ran and attached to the scene.
                self.assertIsNotNone(scene.world, spec_key)
                self.assertTrue(scene.world.use_nodes, spec_key)
                bg = scene.world.node_tree.nodes["Background"]
                self.assertEqual(bg.inputs[1].default_value, 0.6)
                self.assertIsNotNone(bg.inputs[0].default_value)
                # Every entity from the spec exists as a built object.
                with open(SPECS[spec_key], encoding="utf-8") as fh:
                    spec = json.load(fh)
                names = {o.name for o in bpy.data.objects}
                for ent in spec["entities"]:
                    self.assertIn(ent["name"], names, f"{spec_key}: missing entity {ent['name']}")
                if spec_key == "twin-studio":
                    floor = next(o for o in bpy.data.objects if o.name == "floor")
                    # plane scale maps to horizontal XY with unit Z (Y-up -> Z-up)
                    self.assertEqual(tuple(floor.scale), (10.0, 8.0, 1.0))
                    cam = next(o for o in bpy.data.objects if o.name == "tour-camera")
                    self.assertEqual(cam.type, "CAMERA")
                if spec_key in ("twin-studio", "cinema-lab"):
                    # Sequencer keyframes were inserted on the scene camera.
                    self.assertIsNotNone(scene.camera, spec_key)
                    self.assertGreater(len(scene.camera.keyframe_log), 0)
                    self.assertTrue(
                        all(isinstance(f, int) for _, f in scene.camera.keyframe_log)
                    )
                else:
                    # arena-dash has no sequencer: setup_sequencer() -> None.
                    self.assertIsNone(scene.camera)

    def test_stdout_byte_count_matches_file(self):
        # R1 defect regression: the printed byte count was len(str) chars;
        # it must equal the real on-disk UTF-8 byte size.
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "b.py"
            proc = run_cli(
                "blender-script", str(SPECS["twin-studio"]), "--out", str(out_path)
            )
            self.assertEqual(proc.returncode, 0, out(proc))
            m = re.search(r"\((\d+) bytes\)", proc.stdout.decode("utf-8"))
            self.assertIsNotNone(m, proc.stdout.decode("utf-8", "replace"))
            self.assertEqual(int(m.group(1)), os.path.getsize(out_path))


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

    def test_render_out_and_gif_out_same_path_rejected(self):
        # R2 defect regression: --out and --gif-out pointing at the same path
        # (directly or via a symlink) used to let the GIF install clobber the
        # MP4. Must fail cleanly before ffmpeg runs or any file is created.
        with tempfile.TemporaryDirectory() as tmp:
            # Direct same path (file does not exist yet).
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", str(Path(tmp) / "r.mp4"), "--gif-out", str(Path(tmp) / "r.mp4"),
                "--scale", "120", "--max-frames", "12",
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("--out and --gif-out must be different paths", err(proc))
            self.assertNotIn("Traceback", out(proc))
            self.assertEqual(list(Path(tmp).iterdir()), [])

            # Symlink variant: link.gif resolves to the very same r.mp4.
            target = Path(tmp) / "r.mp4"
            target.write_bytes(b"OLD")
            lnk = Path(tmp) / "link.gif"
            lnk.symlink_to(target)
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", str(target), "--gif-out", str(lnk),
                "--scale", "120", "--max-frames", "12",
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("--out and --gif-out must be different paths", err(proc))
            self.assertNotIn("Traceback", out(proc))
            self.assertEqual(target.read_bytes(), b"OLD")  # untouched
            self.assertTrue(lnk.is_symlink())
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["link.gif", "r.mp4"])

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

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_gif_out_proc_self_mem_leaves_no_temp_files(self):
        # R1 defect regression: a failing --gif-out install (os.replace into
        # /proc/self/mem -> cross-device OSError) used to strand the temp MP4
        # next to --out. The whole pipeline must clean up on any failure.
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli(
                "render-preview", str(SPECS["cinema-lab"]),
                "--out", str(Path(tmp) / "x.mp4"), "--scale", "120",
                "--max-frames", "12", "--gif-out", "/proc/self/mem",
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("ERROR:", err(proc))
            self.assertNotIn("Traceback", out(proc))
            self.assertEqual(list(Path(tmp).iterdir()), [])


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

    def test_strict_scale_bounds(self):
        # R1 defect regression: compose-reel --scale was unvalidated (any
        # string slipped through to ffmpeg's scale filter).
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("0", "-1", "8", "99999999", "٢٠", "1_0", " 20", "6000"):
                proc = run_cli(
                    "compose-reel", str(SPECS["cinema-lab"]), str(SPECS["twin-studio"]),
                    "--out", str(Path(tmp) / "r.mp4"), "--scale", bad, "--dry-run",
                )
                self.assertEqual(proc.returncode, 1, bad)
                self.assertIn("ERROR:", err(proc), bad)
                self.assertNotIn("Traceback", out(proc), bad)
            # Lower bound still accepts valid input.
            proc = run_cli(
                "compose-reel", str(SPECS["cinema-lab"]), str(SPECS["twin-studio"]),
                "--out", str(Path(tmp) / "r.mp4"), "--scale", "16", "--dry-run",
            )
            self.assertEqual(proc.returncode, 0, out(proc))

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