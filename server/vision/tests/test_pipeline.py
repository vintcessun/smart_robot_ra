"""Config, lazy imports, capture protocol, geometry filter, pseudo-labelling.

Everything here runs with only numpy + opencv installed -- that is the point.
"""

from __future__ import annotations

import importlib
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import cv2
import numpy as np

from bvp.capture.synthetic import make_scene
from bvp.capture.udp_receiver import MjpegUdpReceiver
from bvp.config import Config
from bvp.utils.imageio import imwrite
from bvp.utils.lazy import MissingDependency, available, require
from bvp.utils.paths import DatasetPaths


class TestConfig(unittest.TestCase):
    def test_defaults_load(self):
        cfg = Config.load()
        self.assertEqual(cfg.get("image.width"), 640)
        self.assertEqual(cfg.get("image.height"), 480)
        self.assertEqual(cfg.get("project.classes"), ["target"])

    def test_dotted_and_attribute_access(self):
        cfg = Config.load()
        self.assertEqual(cfg.get("geometry.min_area"), cfg.geometry.min_area)

    def test_cli_overrides_are_typed(self):
        cfg = Config.load(overrides=["teacher.epochs=7", "student.rect=false",
                                     "dataset.split=[0.7,0.2,0.1]", "project.name=xyz"])
        self.assertEqual(cfg.get("teacher.epochs"), 7)
        self.assertIs(cfg.get("student.rect"), False)
        self.assertEqual(cfg.get("dataset.split"), [0.7, 0.2, 0.1])
        self.assertEqual(cfg.get("project.name"), "xyz")

    def test_bad_override_raises(self):
        with self.assertRaises(ValueError):
            Config.load(overrides=["no_equals_sign"])

    def test_snapshot(self):
        cfg = Config.load()
        with tempfile.TemporaryDirectory() as td:
            p = cfg.snapshot(td, extra={"stage": "test"})
            self.assertTrue(p.exists())
            self.assertIn("_snapshot", p.read_text(encoding="utf-8"))

    def test_config_defaults_match_code_defaults(self):
        """configs/default.yaml and the in-code defaults must not drift apart."""
        from bvp.annotation.geometry_filter import DEFAULT_GEOMETRY
        from bvp.vision.quadfit import DEFAULT_CORNERS

        cfg = Config.load()
        mismatched = []
        for section, defaults in (("geometry", DEFAULT_GEOMETRY),
                                  ("corners", DEFAULT_CORNERS)):
            for k, v in defaults.items():
                y = cfg.get(f"{section}.{k}")
                if y is not None and y != v:
                    mismatched.append((f"{section}.{k}", v, y))
        self.assertFalse(mismatched, f"code/YAML default drift: {mismatched}")

    def test_every_corner_default_is_documented_in_the_yaml(self):
        """A knob that exists only in code cannot be tuned from the CLI."""
        from bvp.vision.quadfit import DEFAULT_CORNERS

        cfg = Config.load()
        missing = [k for k in DEFAULT_CORNERS if cfg.get(f"corners.{k}") is None]
        self.assertFalse(missing, f"corner settings missing from configs/default.yaml: {missing}")


class TestTwoStageSchedule(unittest.TestCase):
    """The freeze point, and shipping the better stage rather than the last one."""

    def test_fitness_prefers_tighter_boxes(self):
        from bvp.training.two_stage import _fitness

        loose = {"mAP50": 0.995, "mAP50-95": 0.616}
        tight = {"mAP50": 0.995, "mAP50-95": 0.778}
        self.assertGreater(_fitness(tight), _fitness(loose))
        self.assertEqual(_fitness(None), -1.0)
        self.assertEqual(_fitness({"mAP50": "x"}), -1.0)

    def test_config_merge_keeps_untouched_siblings(self):
        """A partial override must not wipe the rest of the stage."""
        from bvp.training.two_stage import DEFAULT_TWO_STAGE, merged

        m = merged({"two_stage": {"stage2": {"lr0": 0.0002}}})
        self.assertEqual(m["stage2"]["lr0"], 0.0002)
        self.assertEqual(m["stage2"]["epochs"], DEFAULT_TWO_STAGE["stage2"]["epochs"])
        self.assertEqual(m["stage1"]["freeze"], DEFAULT_TWO_STAGE["stage1"]["freeze"])

    def test_yaml_and_code_defaults_agree(self):
        from bvp.training.two_stage import DEFAULT_TWO_STAGE

        cfg = Config.load()
        for stage in ("stage1", "stage2"):
            for k, v in DEFAULT_TWO_STAGE[stage].items():
                self.assertEqual(cfg.get(f"two_stage.{stage}.{k}"), v,
                                 f"drift on two_stage.{stage}.{k}")
        self.assertEqual(cfg.get("two_stage.model"), DEFAULT_TWO_STAGE["model"])

    def test_backbone_end_is_read_from_the_model_not_hard_coded(self):
        """freeze=10 must be the SPPF boundary, not a magic number."""
        from bvp.training.two_stage import backbone_end

        class _M:
            pass

        class _SPPF:
            pass

        holder, inner = _M(), _M()
        inner.model = [_M(), _M(), _SPPF(), _M()]
        inner.model[2].__class__.__name__ = "SPPF"
        holder.model = inner
        self.assertEqual(backbone_end(holder), 3)
        self.assertEqual(backbone_end(_M()), 10)   # graceful fallback


class TestStudentRunLayout(unittest.TestCase):
    """Ablation arms must not scatter themselves beside the stage directory."""

    def _kwargs(self, tag, freeze=None):
        from bvp.training.common import build_train_kwargs

        cfg = Config.load()
        section = dict(cfg.as_dict().get("student", {}))
        run_dir = Path("runs") / "student"
        over = {}
        if freeze is not None:
            over["freeze"] = int(freeze)
        if tag and tag != "student":
            project, name = run_dir, tag
        else:
            project, name = run_dir.parent, "student"
        over["name"] = name
        return build_train_kwargs(section, Path("d.yaml"), project, name, 1, over)

    def test_tagged_runs_live_under_the_stage_dir(self):
        k = self._kwargs("t_highmid")
        self.assertEqual(Path(k["project"]).as_posix(), "runs/student")
        self.assertEqual(k["name"], "t_highmid")

    def test_untagged_run_keeps_the_original_location(self):
        k = self._kwargs("student")
        self.assertEqual(Path(k["project"]).as_posix(), "runs")
        self.assertEqual(k["name"], "student")

    def test_freeze_is_passed_through(self):
        self.assertEqual(self._kwargs("x", freeze=10)["freeze"], 10)
        self.assertNotIn("freeze", self._kwargs("x"))


class TestLazyImports(unittest.TestCase):
    def test_no_torch_at_import_time(self):
        """Importing the whole package must never pull in torch.

        Runs in a *fresh subprocess*: inside the pytest process another test has
        almost certainly already resolved a device (which legitimately imports
        torch), so an in-process check would be meaningless. Before torch was
        installed this test passed vacuously -- the subprocess makes it real.
        """
        import subprocess

        code = (
            "import sys;"
            "mods=['bvp','bvp.cli','bvp.config','bvp.vision.cv_baseline',"
            "'bvp.annotation.pseudo_label','bvp.annotation.sam_segment',"
            "'bvp.annotation.geometry_filter','bvp.annotation.review',"
            "'bvp.annotation.active_learning','bvp.annotation.sample_initial',"
            "'bvp.training.common','bvp.training.train_teacher','bvp.training.train_student',"
            "'bvp.training.distill','bvp.inference.detector','bvp.inference.bench',"
            "'bvp.evaluation.end_to_end','bvp.dataset.build_dataset',"
            "'bvp.capture.udp_receiver','bvp.utils.device'];"
            "import importlib;"
            "[importlib.import_module(m) for m in mods];"
            "leaked=[m for m in ('torch','ultralytics','torchvision','segment_anything') "
            "if m in sys.modules];"
            "print('LEAKED:'+','.join(leaked) if leaked else 'CLEAN')"
        )
        tools_dir = Path(__file__).resolve().parent.parent
        out = subprocess.run(
            [sys.executable, "-c", code], cwd=str(tools_dir),
            capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(out.returncode, 0, f"import failed:\n{out.stderr}")
        self.assertIn("CLEAN", out.stdout,
                      f"heavy dependency imported eagerly: {out.stdout.strip()}")

    def test_all_modules_import(self):
        """Every module imports cleanly in this process (catches syntax errors)."""
        for mod in ("bvp", "bvp.cli", "bvp.vision.cv_baseline", "bvp.annotation.pseudo_label",
                    "bvp.annotation.sam_segment", "bvp.training.train_teacher",
                    "bvp.training.train_student", "bvp.training.distill",
                    "bvp.inference.detector", "bvp.inference.bench",
                    "bvp.evaluation.end_to_end", "bvp.dataset.build_dataset",
                    "bvp.annotation.review", "bvp.annotation.active_learning",
                    "bvp.annotation.sample_initial", "bvp.utils.device"):
            importlib.import_module(mod)

    def test_missing_dependency_message_is_actionable(self):
        if available("torch"):
            self.skipTest("torch is installed here")
        with self.assertRaises(MissingDependency) as ctx:
            require("torch")
        msg = str(ctx.exception)
        self.assertIn("uv pip install", msg)
        self.assertIn("train", msg)


class TestDeviceResolution(unittest.TestCase):
    """`device: auto` must mean the same thing everywhere."""

    def test_spellings(self):
        from bvp.utils.device import resolve

        for spec in ("auto", "", "cpu", "cuda", "cuda:0", "0", "gpu", "mps", None):
            d = resolve(spec, quiet=True)
            with self.subTest(spec=spec):
                self.assertIn(d.kind, ("cuda", "cpu", "mps"))
                self.assertTrue(d.torch)
                self.assertTrue(d.ultralytics)

    def test_cpu_is_always_honoured(self):
        from bvp.utils.device import resolve

        d = resolve("cpu", quiet=True)
        self.assertEqual(d.kind, "cpu")
        self.assertEqual(d.torch, "cpu")
        self.assertEqual(d.ultralytics, "cpu")
        self.assertFalse(d.supports_half())

    def test_ultralytics_vs_torch_formatting(self):
        from bvp.utils.device import resolve

        d = resolve("auto", quiet=True)
        if d.is_cuda:
            self.assertEqual(d.torch, f"cuda:{d.index}")
            self.assertEqual(d.ultralytics, str(d.index))
            self.assertGreater(d.total_vram_mb, 0)
        else:
            self.assertEqual(d.torch, d.ultralytics)

    def test_out_of_range_index_falls_back(self):
        from bvp.utils.device import resolve

        d = resolve("cuda:99", quiet=True)
        self.assertIn(d.kind, ("cuda", "cpu"))
        if d.is_cuda:
            self.assertEqual(d.index, 0)

    def test_half_policy(self):
        from bvp.utils.device import resolve, resolve_half

        cpu = resolve("cpu", quiet=True)
        self.assertFalse(resolve_half("auto", cpu))
        self.assertFalse(resolve_half(True, cpu), "fp16 must never be forced on CPU")
        auto = resolve("auto", quiet=True)
        self.assertEqual(resolve_half("auto", auto), auto.is_cuda)
        self.assertFalse(resolve_half("false", auto))

    def test_batch_hint_is_positive(self):
        from bvp.utils.device import max_batch_hint, resolve

        d = resolve("auto", quiet=True)
        prev = 1 << 30
        for size in ("n", "s", "m", "l", "x"):
            b = max_batch_hint(d, size, 640)
            self.assertGreaterEqual(b, 1)
            self.assertLessEqual(b, prev, "bigger models must not suggest a bigger batch")
            prev = b

    def test_precision_kwargs_matches_installed_ultralytics(self):
        from bvp.utils.lazy import available

        if not available("ultralytics"):
            self.skipTest("ultralytics not installed")
        from bvp.training.common import precision_kwargs

        fp16 = precision_kwargs(True)
        fp32 = precision_kwargs(False)
        # exactly one spelling, and it must be one ultralytics accepts
        self.assertTrue(set(fp16) <= {"half", "quantize"})
        self.assertTrue(set(fp32) <= {"half", "quantize"})
        from ultralytics.cfg import DEFAULT_CFG

        if hasattr(DEFAULT_CFG, "quantize"):
            self.assertEqual(fp16, {"quantize": 16}, "should use the modern 'quantize' arg")
        else:
            self.assertEqual(fp16, {"half": True})

    def test_detector_reports_its_device(self):
        from bvp.inference.detector import OnlineDetector

        cfg = Config.load()
        det = OnlineDetector(cfg, backend="cv")
        self.assertEqual(det.device_str, "cpu", "cv backend must not need a GPU")


class TestCaptureProtocol(unittest.TestCase):
    """Exercises the real socket path against a local sender.

    Mirrors the measured firmware behaviour: one datagram == one whole JPEG,
    starting with FF D8, usually with trailing padding after FF D9.
    """

    def _send(self, port, payloads, delay=0.01):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        time.sleep(0.25)
        for p in payloads:
            s.sendto(p, ("127.0.0.1", port))
            time.sleep(delay)
        s.close()

    def test_receives_and_saves_padded_jpegs(self):
        scene = make_scene(160, 120, np.random.default_rng(0))
        ok, buf = cv2.imencode(".jpg", scene.image)
        self.assertTrue(ok)
        jpeg = buf.tobytes()
        # the board appends padding after EOI on ~74% of frames
        payloads = [jpeg, jpeg + b"\x00\x00", jpeg + b"\xd9\x00", jpeg]
        garbage = [b"not-a-jpeg-at-all"]

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            port = 8100 + (int(time.time()) % 300)
            rx = MjpegUdpReceiver(host="127.0.0.1", port=port, socket_timeout=1.0)
            with rx:
                t = threading.Thread(target=self._send, args=(port, payloads + garbage))
                t.start()
                stats = rx.run(td / "images", td / "meta", session_id="testsess",
                               duration_s=4, max_frames=len(payloads), log_every=0)
                t.join()

            self.assertEqual(stats.frames_decoded, len(payloads),
                             f"padded frames were dropped: {stats.summary()}")
            self.assertEqual(stats.frames_written, len(payloads))
            self.assertEqual(stats.dropped_decode, 0)
            files = sorted((td / "images").glob("*.jpg"))
            self.assertEqual(len(files), len(payloads))
            img = cv2.imread(str(files[0]))
            self.assertIsNotNone(img)
            self.assertEqual(img.shape[:2], (120, 160))

            meta = (td / "meta" / "testsess.jsonl").read_text(encoding="utf-8").strip().splitlines()
            kinds = [json.loads(m)["type"] for m in meta]
            self.assertIn("session", kinds)
            self.assertIn("frame", kinds)
            self.assertIn("session_end", kinds)
            frame = json.loads(next(m for m in meta if json.loads(m)["type"] == "frame"))
            for key in ("session_id", "frame_index", "recv_time", "src_addr", "raw_bytes",
                        "width", "height"):
                self.assertIn(key, frame)

    def test_corrupt_frame_is_counted_not_crashed(self):
        payload = b"\xff\xd8" + b"\x00" * 500  # SOI but undecodable
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            port = 8400 + (int(time.time()) % 300)
            rx = MjpegUdpReceiver(host="127.0.0.1", port=port, socket_timeout=1.0)
            with rx:
                t = threading.Thread(target=self._send, args=(port, [payload]))
                t.start()
                stats = rx.run(td / "images", td / "meta", session_id="bad", duration_s=2.5, log_every=0)
                t.join()
            self.assertEqual(stats.frames_written, 0)
            self.assertGreaterEqual(stats.datagrams, 1)


class TestGeometryFilter(unittest.TestCase):
    def test_accepts_a_real_target(self):
        from bvp.annotation.geometry_filter import evaluate
        from bvp.vision.cv_baseline import detect_best

        cfg = Config.load().as_dict()
        sc = make_scene(640, 480, np.random.default_rng(11), angle=18, perspective=0.05,
                        blur=0.3, noise=1.0, distractors=0, size_frac=0.4)
        det = detect_best(sc.image, cfg)
        self.assertIsNotNone(det)
        rep = evaluate(sc.image, mask=det.mask, bbox=det.bbox, corners=det.corners, cfg=cfg)
        self.assertTrue(rep.passed, f"real target rejected: {rep.messages}")

    def test_rejects_a_bright_region(self):
        from bvp.annotation.geometry_filter import evaluate

        cfg = Config.load().as_dict()
        img = np.full((480, 640, 3), 210, np.uint8)
        mask = np.zeros((480, 640), np.uint8)
        mask[100:250, 200:400] = 255           # a bright, perfectly rectangular region
        rep = evaluate(img, mask=mask, bbox=(200, 100, 400, 250), cfg=cfg)
        self.assertFalse(rep.passed)
        self.assertTrue({"black_ratio", "mean_gray", "contrast"} & set(rep.failures))

    def test_rejects_a_circle(self):
        """A dark disc must be rejected.

        Note which rule fires: a circle's rectangularity is pi/4 = 0.785, which
        now PASSES the perspective-relaxed 0.55 threshold. It is the flat
        interior (no white grid/digits) that rejects it -- exactly the job the
        structure gate was added to do.
        """
        from bvp.annotation.geometry_filter import evaluate

        cfg = Config.load().as_dict()
        img = np.full((480, 640, 3), 210, np.uint8)
        cv2.circle(img, (320, 240), 90, (12, 12, 12), -1)
        mask = np.zeros((480, 640), np.uint8)
        cv2.circle(mask, (320, 240), 90, 255, -1)
        rep = evaluate(img, mask=mask, bbox=(230, 150, 410, 330), corners=None, cfg=cfg)
        self.assertFalse(rep.passed)
        self.assertTrue({"bright_frac", "bright_blobs"} & set(rep.failures),
                        f"expected the interior-structure rules to fire, got {rep.failures}")

    def test_rectangularity_still_rejects_a_ragged_shape(self):
        """The rectangularity rule must still bite on a genuinely non-rect shape."""
        from bvp.annotation.geometry_filter import evaluate

        cfg = Config.load().as_dict()
        img = np.full((480, 640, 3), 210, np.uint8)
        pts = np.array([[320, 120], [420, 300], [320, 250], [220, 300]], np.int32)  # arrow/star
        cv2.fillPoly(img, [pts], (12, 12, 12))
        mask = np.zeros((480, 640), np.uint8)
        cv2.fillPoly(mask, [pts], 255)
        rep = evaluate(img, mask=mask, bbox=(220, 120, 420, 300), cfg=cfg)
        self.assertFalse(rep.passed)
        self.assertIn("rectangularity", rep.failures)

    def test_rejects_a_tiny_speck(self):
        from bvp.annotation.geometry_filter import evaluate

        cfg = Config.load().as_dict()
        img = np.full((480, 640, 3), 210, np.uint8)
        img[100:105, 100:105] = 5
        mask = np.zeros((480, 640), np.uint8)
        mask[100:105, 100:105] = 255
        rep = evaluate(img, mask=mask, bbox=(100, 100, 105, 105), cfg=cfg)
        self.assertFalse(rep.passed)
        self.assertIn("area_min", rep.failures)

    def test_quality_is_monotone(self):
        from bvp.annotation.geometry_filter import evaluate
        from bvp.vision.cv_baseline import detect_best

        cfg = Config.load().as_dict()
        sc = make_scene(640, 480, np.random.default_rng(12), angle=5, perspective=0.0,
                        blur=0.0, noise=0.0, distractors=0, size_frac=0.45)
        det = detect_best(sc.image, cfg)
        good = evaluate(sc.image, mask=det.mask, bbox=det.bbox, corners=det.corners, cfg=cfg)
        img = np.full((480, 640, 3), 210, np.uint8)
        mask = np.zeros((480, 640), np.uint8)
        cv2.circle(mask, (320, 240), 60, 255, -1)
        bad = evaluate(img, mask=mask, bbox=(260, 180, 380, 300), cfg=cfg)
        self.assertGreater(good.quality(), bad.quality())


class TestSamFallback(unittest.TestCase):
    def test_degrades_to_opencv_without_sam(self):
        from bvp.annotation.sam_segment import SamSegmenter

        cfg = Config.load().as_dict()
        seg = SamSegmenter(cfg)
        self.assertIn(seg.backend, ("cv", "sam", "sam2"))
        sc = make_scene(640, 480, np.random.default_rng(13), angle=10, perspective=0.0,
                        blur=0.0, noise=0.0, distractors=0, size_frac=0.4)
        res = seg.segment(sc.image, sc.bbox, cfg)
        self.assertTrue(res.ok, res.reason)
        self.assertIsNotNone(res.mask)
        self.assertGreater(int((res.mask > 0).sum()), 100)

    def test_explicit_cv_backend(self):
        from bvp.annotation.sam_segment import SamSegmenter

        cfg = Config.load(overrides=["sam.backend=cv"]).as_dict()
        seg = SamSegmenter(cfg)
        self.assertEqual(seg.backend, "cv")

    def test_disabled_sam(self):
        from bvp.annotation.sam_segment import SamSegmenter

        cfg = Config.load(overrides=["sam.enabled=false"]).as_dict()
        self.assertEqual(SamSegmenter(cfg).backend, "cv")


class TestPseudoLabelEndToEnd(unittest.TestCase):
    def test_cv_backend_produces_legal_labels(self):
        """Full pseudo-labelling run with no neural network at all."""
        from bvp.annotation import pseudo_label
        from bvp.utils.yolo_labels import read_label

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            cfg = Config.load(overrides=[f"paths.dataset={td / 'dataset'}", f"paths.root={td}"])
            paths = DatasetPaths(Path(cfg.get("paths.dataset")))
            paths.ensure()
            rng = np.random.default_rng(21)
            for i in range(10):
                sc = make_scene(640, 480, np.random.default_rng(int(rng.integers(0, 1 << 30))),
                                with_target=(i < 8), size_frac=0.4, perspective=0.05)
                imwrite(paths.raw_images / f"sess_000000_{i:06d}.jpg", sc.image)

            index = pseudo_label.run(paths.raw_images, paths, cfg, backend="cv",
                                     limit=0, use_sam=True, save_preview=True)
            self.assertEqual(index["n_images"], 10)
            self.assertTrue(paths.pseudo_index.exists())
            self.assertTrue(paths.review_queue.exists())

            labels = list(paths.pseudo_labels.glob("*.txt"))
            self.assertGreater(len(labels), 0, "no pseudo labels produced")
            for lp in labels:
                lf = read_label(lp, num_classes=1)
                self.assertTrue(lf.ok, f"{lp.name}: {[i.message for i in lf.issues]}")
            self.assertGreater(len(list(paths.pseudo_preview.glob("*.jpg"))), 0)
            self.assertGreater(len(list(paths.pseudo_polygons.glob("*.json"))), 0)

            # every polygon json must carry corners in TL,TR,BR,BL order:
            # clockwise on screen, starting at the corner nearest the quad's
            # bounding-box top-left (NOT simply the top-most point)
            from bvp.vision.corners import is_clockwise

            for pj in paths.pseudo_polygons.glob("*.json"):
                data = json.loads(pj.read_text(encoding="utf-8"))
                for obj in data["objects"]:
                    if obj["corners"]:
                        pts = np.array(obj["corners"], float)
                        self.assertEqual(pts.shape, (4, 2))
                        self.assertTrue(is_clockwise(pts), f"{pj.name}: not clockwise")
                        d = np.linalg.norm(pts - pts.min(axis=0), axis=1)
                        self.assertAlmostEqual(float(d[0]), float(d.min()), places=3,
                                               msg=f"{pj.name}: first corner is not the TL slot")

    def test_active_learning_ranks_and_copies(self):
        from bvp.annotation import pseudo_label
        from bvp.annotation.active_learning import select_hard_samples

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            cfg = Config.load(overrides=[f"paths.dataset={td / 'dataset'}", f"paths.root={td}",
                                         "active_learning.batch_size=3"])
            paths = DatasetPaths(Path(cfg.get("paths.dataset")))
            paths.ensure()
            rng = np.random.default_rng(31)
            for i in range(12):
                sc = make_scene(640, 480, np.random.default_rng(int(rng.integers(0, 1 << 30))),
                                with_target=(i % 4 != 0))
                imwrite(paths.raw_images / f"sess_000000_{i:06d}.jpg", sc.image)
            pseudo_label.run(paths.raw_images, paths, cfg, backend="cv", use_sam=False,
                             save_preview=False)
            manifest = select_hard_samples(paths, cfg, n=3)
            self.assertLessEqual(manifest["n_selected"], 3)
            self.assertEqual(manifest["n_selected"], len(list(paths.needs_label_images.glob("*.jpg"))))
            if manifest["n_selected"] > 1:
                scores = [s["score"] for s in manifest["selected"]]
                self.assertEqual(scores, sorted(scores, reverse=True), "not ranked by difficulty")


class TestSampling(unittest.TestCase):
    def test_dedup_beats_random_on_a_video_like_pool(self):
        """Consecutive frames must not all be selected."""
        from bvp.annotation.sample_initial import sample_initial

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            cfg = Config.load(overrides=[f"paths.dataset={td / 'dataset'}", f"paths.root={td}",
                                         "sampling.include_no_target_guess=false"])
            paths = DatasetPaths(Path(cfg.get("paths.dataset")))
            paths.ensure()
            # 8 distinct scenes, each repeated 10x with tiny jitter (a "video")
            rng = np.random.default_rng(41)
            for scene_id in range(8):
                base = make_scene(640, 480, np.random.default_rng(1000 + scene_id))
                for k in range(10):
                    img = np.clip(base.image.astype(int) + rng.integers(-2, 2, base.image.shape),
                                  0, 255).astype(np.uint8)
                    imwrite(paths.raw_images / f"s{scene_id:02d}_000000_{k:06d}.jpg", img)

            manifest = sample_initial(paths.raw_images, paths.manual_images, cfg, n=8,
                                      metadata_dir=paths.raw_metadata)
            self.assertLessEqual(manifest["n_after_dedup"], 40,
                                 "near-duplicate removal barely fired on a video-like pool")
            self.assertGreater(manifest["n_selected"], 0)
            # every selected frame also gets an empty label stub
            for f in manifest["files"]:
                stub = paths.manual_labels / (Path(f["name"]).stem + ".txt")
                self.assertTrue(stub.exists())


if __name__ == "__main__":
    unittest.main()
