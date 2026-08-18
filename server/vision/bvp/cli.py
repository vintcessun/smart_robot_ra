"""Unified command line entry point.

    python main.py collect | sample | train-teacher | pseudo-label | review
                  | select-hard | build-dataset | train-student | evaluate
                  | infer | baseline | synth | selftest | info
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import Config
from .utils.logging_utils import get_logger, setup_logging
from .utils.paths import DatasetPaths, RunPaths
from .utils.seed import seed_everything

log = get_logger("bvp.cli")


# --------------------------------------------------------------------- setup
def _common(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    p.add_argument("--config", default=None, help="YAML config (default: configs/default.yaml)")
    p.add_argument("--set", dest="overrides", action="append", default=[],
                   metavar="KEY=VALUE", help="override any config key, e.g. --set teacher.epochs=200")
    p.add_argument("--seed", type=int, default=None, help="override project.seed")
    p.add_argument("--log-level", default=None, choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return p


def _bootstrap(args) -> tuple[Config, DatasetPaths, RunPaths]:
    cfg = Config.load(args.config, args.overrides)
    if args.seed is not None:
        cfg.set("project.seed", int(args.seed))
    level = args.log_level or cfg.get("logging.level", "INFO")
    runs = RunPaths(cfg.path("paths.runs", "runs"))
    log_dir = runs.stage("logs") if cfg.get("logging.to_file", True) else None
    setup_logging(level, log_dir, tag=getattr(args, "command", "bvp"))
    seed_everything(int(cfg.get("project.seed", 1337)))
    paths = DatasetPaths(cfg.path("paths.dataset", "dataset"))
    return cfg, paths, runs


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


# ------------------------------------------------------------------ commands
def cmd_init(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    paths.ensure()
    runs.ensure()
    print(f"dataset tree -> {paths.root}")
    for d in paths.all_dirs():
        print(f"  {d.relative_to(paths.root.parent)}")
    print(f"runs tree    -> {runs.root}")
    return 0


def cmd_info(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    from .utils.lazy import available
    from .utils.paths import list_images

    info = {
        "config_source": str(cfg.source),
        "repo_root": str(cfg.repo_root),
        "dataset_root": str(paths.root),
        "runs_root": str(runs.root),
        "image": cfg.section("image"),
        "counts": {
            "raw": len(list_images(paths.raw_images)),
            "manual_images": len(list_images(paths.manual_images)),
            "manual_labels": len(list(paths.manual_labels.glob("*.txt"))) if paths.manual_labels.exists() else 0,
            "pseudo_images": len(list_images(paths.pseudo_images)),
            "reviewed_images": len(list_images(paths.reviewed_images)),
            "needs_label": len(list_images(paths.needs_label_images)),
            "final_train": len(list_images(paths.final_images("train"))),
            "final_val": len(list_images(paths.final_images("val"))),
            "final_test": len(list_images(paths.final_images("test"))),
        },
        "optional_dependencies": {
            "torch": available("torch"),
            "ultralytics": available("ultralytics"),
            "segment_anything": available("segment_anything"),
            "sam2": available("sam2"),
        },
    }
    if available("torch"):
        import torch

        from .utils.device import resolve

        dev = resolve(cfg.get("inference.device", "auto"), quiet=True)
        info["torch"] = {
            "version": torch.__version__,
            "cuda_build": torch.version.cuda,
            "cuda_available": torch.cuda.is_available(),
        }
        info["device"] = dev.as_dict()
    else:
        info["torch"] = None
        info["device"] = {"resolved": "cpu", "note": "torch not installed; only the cv backend works"}
    _print(info)
    return 0


def cmd_collect(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    from .capture.udp_receiver import MjpegUdpReceiver, new_session_id

    c = cfg.section("capture")
    paths.ensure()
    rx = MjpegUdpReceiver(
        host=args.host or c.get("host", "0.0.0.0"),
        port=args.port or int(c.get("port", 8005)),
        recv_buffer=int(c.get("recv_buffer", 65536)),
        so_rcvbuf=int(c.get("so_rcvbuf", 1 << 20)),
        socket_timeout=float(c.get("socket_timeout", 2.0)),
    )
    session = args.session or new_session_id()
    with rx:
        stats = rx.run(
            paths.raw_images, paths.raw_metadata,
            session_id=session,
            save_every_n=int(args.every or c.get("save_every_n", 1)),
            min_interval_ms=int(c.get("min_interval_ms", 0)),
            max_frames=int(args.max_frames if args.max_frames is not None else c.get("max_frames", 0)),
            duration_s=float(args.duration if args.duration is not None else c.get("duration_s", 0)),
            save_format=args.format or c.get("save_format", "jpg"),
            jpeg_quality=int(c.get("jpeg_quality", 95)),
            preview=bool(args.preview or c.get("preview", False)),
            expect_size=(int(cfg.get("image.width", 640)), int(cfg.get("image.height", 480))),
        )
    out = runs.stage("capture") / f"{session}.json"
    out.write_text(json.dumps(stats.as_dict(), indent=2), encoding="utf-8")
    print(stats.summary())
    if stats.frames_written == 0:
        log.error(
            "no frames stored. Check that the board is powered, on the same network, and that "
            "platformio.ini [connection] host = this PC's current IP."
        )
        return 1
    return 0


def cmd_synth(args) -> int:
    """Generate synthetic frames (testing / smoke-test data, no hardware needed)."""
    cfg, paths, runs = _bootstrap(args)
    import numpy as np

    from .capture.synthetic import make_scene
    from .utils.imageio import imwrite
    from .utils.yolo_labels import YoloBox, write_label

    paths.ensure()
    w = int(cfg.get("image.width", 640))
    h = int(cfg.get("image.height", 480))
    n = int(args.n)
    sessions = max(1, int(args.sessions))
    rng = np.random.default_rng(int(cfg.get("project.seed", 1337)))
    written = 0
    meta_lines = []
    for s in range(sessions):
        session = f"{args.session or 'synth'}{s:02d}_000000"
        for i in range(n // sessions):
            sc = make_scene(w, h, np.random.default_rng(int(rng.integers(0, 1 << 31))),
                            with_target=(rng.random() > 0.12))
            name = f"{session}_{i:06d}.jpg"
            imwrite(paths.raw_images / name, sc.image)
            meta_lines.append(json.dumps({
                "type": "frame", "session_id": session, "frame_index": i, "file": name,
                "recv_time": 0, "src_addr": "synthetic", "raw_bytes": 0,
                "width": w, "height": h, "synthetic": True, "gt": sc.meta,
            }))
            if args.with_labels:
                boxes = []
                if sc.has_target and sc.bbox is not None:
                    boxes = [YoloBox.from_xyxy(sc.bbox, w, h, 0, 1.0)]
                write_label(paths.manual_labels / (Path(name).stem + ".txt"), boxes)
                imwrite(paths.manual_images / name, sc.image)
            written += 1
        (paths.raw_metadata / f"{session}.jsonl").write_text("\n".join(meta_lines) + "\n", encoding="utf-8")
        meta_lines = []
    print(f"wrote {written} synthetic frames ({sessions} session(s)) -> {paths.raw_images}")
    if args.with_labels:
        print(f"ground-truth labels -> {paths.manual_labels}")
    return 0


def cmd_sample(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    from .annotation.sample_initial import sample_initial

    paths.ensure()
    manifest = sample_initial(
        args.src or paths.raw_images, paths.manual_images, cfg,
        n=args.n, metadata_dir=paths.raw_metadata, dry_run=args.dry_run,
    )
    print(f"\nselected {manifest['n_selected']} frames -> {paths.manual_images}")
    print("Now hand-label them (YOLO txt) into:", paths.manual_labels)
    print("Suggested tools: labelImg, X-AnyLabeling, Label Studio, CVAT.")
    return 0


def cmd_train_teacher(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    from .training import train_teacher

    if args.device:
        cfg.set("teacher.device", args.device)
    if args.batch is not None:
        cfg.set("teacher.batch", args.batch)
    out = train_teacher.train(paths, cfg, runs.root, model=args.model,
                              data_yaml=args.data, resume=args.resume)
    _print(out)
    return 0


def cmd_train_two_stage(args) -> int:
    """Stage 1: frozen backbone, train neck+head. Stage 2: full fine-tune."""
    cfg, paths, runs = _bootstrap(args)
    from .training import two_stage

    if args.device:
        cfg.set("teacher.device", args.device)
    if args.batch is not None:
        cfg.set("teacher.batch", args.batch)
    stages = tuple(int(s) for s in (args.stages or [1, 2]))
    out = two_stage.train(paths, cfg, runs.root, model=args.model, data_yaml=args.data,
                          tag=args.tag, stages=stages,
                          overwrite_weights=args.overwrite_weights)
    cfg.snapshot(runs.stage("teacher"), extra={"stage": "two_stage", "tag": args.tag})
    _print(out)
    return 0


def cmd_pseudo_label(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    from .annotation import pseudo_label

    index = pseudo_label.run(
        args.src or paths.raw_images, paths, cfg,
        backend=args.backend, weights=args.weights, limit=args.limit,
        use_sam=(None if args.sam is None else args.sam),
        save_preview=not args.no_preview,
        segment_labels=args.segment,
        device=args.device or "auto",
        batch=args.batch,
    )
    stage = runs.stage("pseudo_label")
    (stage / "summary.json").write_text(json.dumps(
        {k: v for k, v in index.items() if k != "items"}, indent=2), encoding="utf-8")
    cfg.snapshot(stage, extra={"stage": "pseudo_label"})
    _print({k: v for k, v in index.items() if k != "items"})
    return 0


def cmd_bootstrap_labels(args) -> int:
    """OpenCV baseline -> YOLO labels, dropping its misses instead of faking negatives."""
    cfg, paths, runs = _bootstrap(args)
    from .annotation import bootstrap as cb
    from .dataset.frame_quality import CAPTURE_TEST_SESSIONS

    if args.retier:
        _print(cb.retier(paths, cfg))
        return 0

    report = cb.run(
        args.src or paths.raw_images, paths, cfg,
        negative_sessions=tuple(args.negative),
        contaminated=cb.parse_ranges(args.contaminated),
        exclude_sessions=tuple(args.exclude) if args.exclude else CAPTURE_TEST_SESSIONS,
        limit_per_session=args.limit,
        save_preview=args.preview or None,
        backend=args.backend, weights=args.weights,
        device=args.device or "auto", conf=args.conf, batch=args.batch,
        positive_ranges=cb.parse_ranges(args.positive_ranges),
    )
    stage = runs.stage("pseudo_label")
    (stage / "bootstrap_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    cfg.snapshot(stage, extra={"stage": "bootstrap_labels"})
    print()
    print(cb.format_table(report))
    t = report["totals"]
    print(f"\nscore percentiles: {json.dumps(report['score_percentiles'])}")
    print(f"\naccepted pseudo-label frames : {t['n_labelled']}")
    print(f"discarded (CV found nothing) : {t['n_missed_discarded']}   "
          "<- NOT written as empty labels")
    print(f"verified negative frames     : {t['n_negative_empty']} "
          f"(of which OpenCV false-positives: {t['negative_cv_false_positive']})")
    print(f"contaminated frames skipped  : {t['n_excluded_contaminated']}")
    return 0


def cmd_review(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    from .annotation import review as rv

    if args.promote_accepted:
        n = rv.promote_accepted(paths, cfg)
        print(f"promoted {n} auto-accepted items")
        return 0
    if args.export_contact_sheet:
        rv.export_contact_sheet(paths, args.export_contact_sheet)
        return 0
    if args.decide:
        rv.decide_batch(paths, args.decide)
        return 0
    try:
        state = rv.review(paths, cfg, include_accepted=args.include_accepted, start=args.start)
    except rv.HeadlessError as exc:
        log.error("%s", exc)
        return 2
    _print(state.get("counts", {}))
    return 0


def cmd_select_hard(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    from .annotation.active_learning import select_hard_samples

    manifest = select_hard_samples(paths, cfg, n=args.n)
    (runs.stage("active_learning") / "hard_samples.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"\n{manifest['n_selected']} frames need a human -> {manifest['out_dir']}")
    return 0


def cmd_build_dataset(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    from .dataset import build_dataset

    summary = build_dataset.build(paths, cfg, include_pseudo=args.include_pseudo,
                                  dry_run=args.dry_run, pseudo_tiers=args.pseudo_tiers,
                                  use_manual=not args.no_manual,
                                  allow_empty_manual=args.allow_empty_manual,
                                  final_dir=args.final_dir)
    _print({k: v for k, v in summary.items() if k != "issues"})
    if summary.get("issues"):
        print("\nfirst issues:")
        for i in summary["issues"][:10]:
            print("  ", i)
    return 0


def cmd_train_student(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    from .training import train_student

    if args.device:
        cfg.set("student.device", args.device)
    if args.batch is not None:
        cfg.set("student.batch", args.batch)
    out = train_student.train(paths, cfg, runs.root, model=args.model,
                              data_yaml=args.data, resume=args.resume,
                              tag=args.tag, freeze=args.freeze,
                              overwrite_weights=args.overwrite_weights,
                              augment_preset=args.augment_preset)
    _print(out)
    return 0


def cmd_validate(args) -> int:
    """Ultralytics validation: P / R / mAP50 / mAP50-95 + confusion matrix + PR curve."""
    cfg, paths, runs = _bootstrap(args)
    from .training.train_student import validate

    data = Path(args.data) if args.data else paths.dataset_yaml
    if args.device:
        cfg.set("student.device", args.device)
    out = validate(cfg, args.weights, data, split=args.split, runs_root=runs.root)
    metrics = Path(out["save_dir"]) / ".."
    mp = runs.stage("evaluation") / "metrics.json"
    payload = json.loads(mp.read_text(encoding="utf-8")) if mp.exists() else {}
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    _ = metrics
    print()
    print(f"plots (confusion matrix, PR / P / R / F1 curves) -> {out['save_dir']}")
    _print(payload.get("metrics", payload))
    return 0


def cmd_distill(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    from .training import distill

    if args.mode != "soft-label":
        from .training.distill import FeatureDistillTrainer

        FeatureDistillTrainer()  # raises NotImplementedError with the plan
    out = distill.soft_label_distill(paths, cfg, args.teacher, runs.root,
                                     student_model=args.model, limit=args.limit)
    _print(out)
    return 0


def cmd_evaluate(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    from .evaluation import end_to_end as e2e

    out_dir = runs.stage("evaluation")
    budget = float(args.budget_ms)
    results = {}

    if args.synthetic:
        for backend in args.backends:
            if backend == "yolo" and not (args.weights and Path(args.weights).exists()):
                log.warning("skipping backend=yolo: no weights at %r", args.weights)
                continue
            r = e2e.evaluate_synthetic(cfg, n=args.n, seed=int(cfg.get("project.seed", 0)),
                                       backend=backend, weights=args.weights,
                                       out_dir=out_dir, budget_ms=budget,
                                       device=args.device or "auto",
                                       half=(None if args.precision is None
                                             else args.precision == "fp16"))
            r["backend"] = backend
            results[f"synthetic_{backend}"] = r
    else:
        images_dir = Path(args.images) if args.images else paths.final_images(args.split)
        labels_dir = Path(args.labels) if args.labels else paths.final_labels(args.split)
        for backend in args.backends:
            if backend == "yolo" and not (args.weights and Path(args.weights).exists()):
                log.warning("skipping backend=yolo: no weights at %r", args.weights)
                continue
            r = e2e.evaluate_dataset(images_dir, labels_dir, cfg, backend=backend,
                                     weights=args.weights, device=args.device or "auto",
                                     limit=args.limit, budget_ms=budget, out_dir=out_dir,
                                     half=(None if args.precision is None
                                           else args.precision == "fp16"))
            r["backend"] = backend
            results[f"{args.split}_{backend}"] = r

    for name, r in results.items():
        t = r["timing"]
        print(f"\n=== {name}  [device={r.get('device', '?')}"
              + (f", {'fp16' if r.get('half') else 'fp32'}]" if r.get("backend") == "yolo" else "]"))
        print(f"  detection success      : {r['detection_success_rate']:.1%}")
        print(f"  corner extraction      : {r['corner_extraction_success_rate']:.1%}")
        print(f"  rectification success  : {r['rectification_success_rate']:.1%}")
        print(f"  end-to-end success     : {r['end_to_end_success_rate']:.1%}")
        if r.get("corner_error_px", {}).get("mean") is not None:
            ce = r["corner_error_px"]
            print(f"  corner error (px)      : mean {ce['mean']} median {ce['median']} p95 {ce['p95']}")
        if r.get("rectified_ssim", {}).get("mean") is not None:
            print(f"  rectified SSIM         : mean {r['rectified_ssim']['mean']} min {r['rectified_ssim']['min']}")
        print("  --- latency ---")
        for k, v in t["stages_ms"].items():
            print(f"  {k:<22}: {v:7.2f} ms")
        print(f"  {'total':<22}: {t['total_mean_ms']:7.2f} ms   budget {t['budget_ms']} ms -> "
              f"{'PASS' if t['pass'] else 'FAIL'}")
        print(f"  {'sustained throughput':<22}: {t['sustained_fps']:6.1f} fps")

    (out_dir / "evaluate_summary.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    return 0


def cmd_baseline(args) -> int:
    """Run the pure-OpenCV baseline and dump annotated previews."""
    cfg, paths, runs = _bootstrap(args)
    import cv2

    from .utils.imageio import draw_box, draw_corners, draw_text_block, imread, imwrite
    from .utils.paths import list_images
    from .vision.cv_baseline import detect
    from .vision.rectify import rectify_object

    src = Path(args.src) if args.src else paths.raw_images
    images = list_images(src)[: args.limit or 0 or None]
    if not images:
        log.error("no images in %s", src)
        return 1
    out = Path(args.out) if args.out else runs.stage("evaluation") / "baseline"
    out.mkdir(parents=True, exist_ok=True)
    (out / "rectified").mkdir(exist_ok=True)

    n_hit = 0
    rows = []
    for p in images:
        img = imread(p)
        if img is None:
            continue
        dets = [d for d in detect(img, cfg.as_dict(), max_det=5) if d.accepted]
        vis = img.copy()
        for d in dets:
            draw_box(vis, d.bbox, (0, 200, 255), 2, f"{d.score:.2f}")
            if d.corners is not None:
                draw_corners(vis, d.corners)
        draw_text_block(vis, [p.name, f"{len(dets)} detection(s)"])
        imwrite(out / p.name, vis, quality=85)
        if dets:
            n_hit += 1
            best = dets[0]
            r = rectify_object(img, best.corners, cfg.section("rectification"))
            if r.ok:
                imwrite(out / "rectified" / p.name, r.image)
        rows.append({"image": p.name, "n": len(dets),
                     "best_score": round(dets[0].score, 4) if dets else 0.0,
                     "metrics": dets[0].metrics if dets else {}})
    (out / "baseline.json").write_text(json.dumps(rows, indent=2, default=str), encoding="utf-8")
    print(f"OpenCV baseline: {n_hit}/{len(images)} images produced a detection ({n_hit / max(1, len(images)):.1%})")
    print(f"annotated previews -> {out}")
    _ = cv2
    return 0


def cmd_infer(args) -> int:
    cfg, paths, runs = _bootstrap(args)
    import cv2

    from .inference.detector import OnlineDetector
    from .utils.imageio import imread, imwrite
    from .utils.paths import list_images

    det = OnlineDetector(cfg, weights=args.weights, backend=args.backend,
                         device=args.device or "auto", budget_ms=float(args.budget_ms),
                         half=(None if args.precision is None else args.precision == "fp16"))
    out = Path(args.out) if args.out else runs.stage("evaluation") / "infer"
    out.mkdir(parents=True, exist_ok=True)
    (out / "rectified").mkdir(exist_ok=True)

    if args.stream:
        import time

        from .capture.udp_receiver import MjpegUdpReceiver
        from .inference.detector import StreamStats

        c = cfg.section("capture")
        rx = MjpegUdpReceiver(port=args.port or int(c.get("port", 8005)),
                              socket_timeout=float(c.get("socket_timeout", 2.0)))
        if args.backend == "yolo":
            det.load()      # resolve device + warm up BEFORE the clock starts
        stats = StreamStats(
            backend=det.backend, device=det.device_str,
            weights=str(det.weights or "") if det.backend == "yolo" else "",
            precision=("fp16" if det.half else "fp32") if det.backend == "yolo" else "n/a",
        )
        n = 0
        t0 = time.time()
        det.timing.start_wall()
        # Every exit path -- `q`, Esc, --limit, Ctrl-C, or an exception -- has to
        # end up printing the summary. Without this the user gets nothing at all
        # on the one path they actually use (pressing q), which is what happened.
        idle_limit = float(args.idle_timeout)
        last_frame = time.time()
        try:
            with rx:
                for item in rx.frames():
                    if item is None:
                        # socket timeout, no datagram. Give up rather than block
                        # forever: the overwhelmingly common cause is another
                        # process already bound to this port (see the message in
                        # the finally block).
                        if idle_limit > 0 and time.time() - last_frame > idle_limit:
                            log.error("no datagram for %.0fs - giving up", idle_limit)
                            break
                        continue
                    last_frame = time.time()
                    img, raw, addr, ts = item
                    res = det.process(img)
                    n += 1
                    stats.processed = n
                    stats.frames_with_detection += int(res.bbox is not None)
                    stats.n_detections += int(res.n_detections)
                    if res.bbox is not None:
                        stats.scores.append(float(res.score))
                    if args.save_every and n % args.save_every == 0:
                        tag = "hit" if res.bbox is not None else "miss"
                        imwrite(out / f"live_{n:06d}_{tag}.jpg", det.annotate(img, res), quality=85)
                        stats.saved_frames += 1
                        if res.rectified is not None:
                            imwrite(out / "rectified" / f"live_{n:06d}.jpg", res.rectified)
                    if args.show:
                        cv2.imshow("bvp infer (q to quit)", det.annotate(img, res))
                        if (cv2.waitKey(1) & 0xFF) in (ord("q"), 27):
                            break
                    if args.limit and n >= args.limit:
                        break
        except KeyboardInterrupt:
            print("\ninterrupted", file=sys.stderr)
        finally:
            det.timing.stop_wall()
            stats.elapsed_s = time.time() - t0
            stats.datagrams = rx.stats.datagrams
            stats.decoded = rx.stats.frames_decoded
            stats.dropped_no_soi = rx.stats.dropped_no_soi
            stats.dropped_decode = rx.stats.dropped_decode
            if args.show:
                try:
                    cv2.destroyAllWindows()
                except cv2.error:
                    pass
            print()
            print(stats.report(det.timing))
            if rx.stats.jpeg_warnings:
                print(f"  {rx.stats.jpeg_warnings} libjpeg warning(s) suppressed "
                      "(truncated frames: a lost UDP fragment, decoded anyway)")
            if stats.processed == 0:
                log.error(
                    "no frames arrived on udp:%d. Two usual causes:\n"
                    "  1) the board is not pushing to this PC's current IP "
                    "(platformio.ini [connection] host)\n"
                    "  2) ANOTHER PROCESS IS ALREADY BOUND TO THIS PORT. Both sockets "
                    "set SO_REUSEADDR so the bind succeeds, but a unicast datagram is "
                    "delivered to only ONE of them on Windows. Close the other preview "
                    "window and retry.", args.port or int(c.get("port", 8005)))
            path = Path(args.save_stats) if args.save_stats else out / "stream_stats.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(stats.as_dict(det.timing), indent=2), encoding="utf-8")
            print(f"\nstats -> {path}")
            print(f"annotated output -> {out}")
        return 0
    else:
        src = Path(args.src) if args.src else paths.final_images("test")
        images = list_images(src)
        if args.limit:
            images = images[: args.limit]
        if not images:
            log.error("no images in %s", src)
            return 1
        for p in images[: min(3, len(images))]:
            im = imread(p)
            if im is not None:
                det.process(im)
        from .inference.detector import Timing

        det.timing = Timing(float(args.budget_ms))
        det.timing.start_wall()
        ok = 0
        for p in images:
            img = imread(p)
            if img is None:
                continue
            res = det.process(img)
            ok += int(res.ok)
            imwrite(out / p.name, det.annotate(img, res), quality=85)
            if res.rectified is not None:
                imwrite(out / "rectified" / p.name, res.rectified)
        det.timing.stop_wall()
        print(f"{ok}/{len(images)} frames produced 4 corners")

    print()
    print(det.timing.report(
        f"Online pipeline ({det.backend}, device={det.device_str}"
        + (f", {'fp16' if det.half else 'fp32'})" if det.backend == "yolo" else ")"),
        extra_budgets={"24.4 fps measured": 1000.0 / 24.4}))
    (out / "timing.json").write_text(json.dumps(det.timing.as_dict(), indent=2), encoding="utf-8")
    print(f"\nannotated output -> {out}")
    return 0


def cmd_quality(args) -> int:
    """Assess frame quality: blur, exposure, plausible-target presence."""
    cfg, paths, runs = _bootstrap(args)
    from .dataset.frame_quality import (
        CAPTURE_TEST_SESSIONS, assess_directory, suggest_thresholds, write_report,
    )

    src = Path(args.src) if args.src else paths.raw_images
    excl = tuple(args.exclude) if args.exclude else CAPTURE_TEST_SESSIONS
    result = assess_directory(src, cfg.section("frame_quality"), exclude_sessions=excl,
                              limit=args.limit, want_candidate=not args.no_candidate)
    out = Path(args.out) if args.out else runs.stage("evaluation") / "frame_quality.json"
    write_report(result, out)

    s = result["summary"]
    print(f"\nframes assessed: {s['n_total']}   usable: {s['n_usable']} "
          f"({s['n_usable'] / max(1, s['n_total']):.1%})")
    print("\nblur (Laplacian variance) percentiles:")
    print("  " + "  ".join(f"p{k}={v}" for k, v in s["blur_percentiles_all"].items()))
    print("\nsuggested blur cut-offs:", json.dumps(suggest_thresholds(result["frames"])))
    print(f"\n{'session':<18}{'n':>6}{'sharp':>7}{'exposed':>9}{'cand':>7}{'usable':>8}{'usable%':>9}")
    print("-" * 64)
    for name, v in s["per_session"].items():
        print(f"{name:<18}{v['n']:>6}{v['n_sharp']:>7}{v['n_exposed']:>9}"
              f"{v['n_candidate']:>7}{v['n_usable']:>8}{v['usable_frac']:>8.0%}")
    print(f"\nreport -> {out}")
    return 0


def _ranges(specs) -> dict:
    """``["s07_negative=31-53"]`` -> ``{"s07_negative": [[31, 53]]}``."""
    from .annotation.bootstrap import parse_ranges

    return parse_ranges(specs)


def cmd_session_report(args) -> int:
    """Detection rate per session against BOTH denominators."""
    cfg, paths, runs = _bootstrap(args)
    from .evaluation.session_report import format_table, run as run_report

    contaminated = _ranges(args.contaminated)

    src = Path(args.src) if args.src else paths.raw_images
    default_name = f"session_report_{args.backend}.json"
    out = Path(args.out) if args.out else runs.stage("evaluation") / default_name

    # Which sessions the model was trained on, so in-sample rows can be marked.
    # Reading it from the build report rather than re-deriving it means the table
    # cannot disagree with the dataset that was actually built.
    split_of: dict = {}
    br = Path(args.build_report) if args.build_report else paths.final / "build_report.json"
    if br.exists():
        try:
            data = json.loads(br.read_text(encoding="utf-8"))
            for split, sess in (data.get("sessions_per_split") or {}).items():
                for s in sess:
                    # group names may be sub-ranges of a session (s07_negative_held_out)
                    split_of.setdefault(s, split)
            for s in list(split_of):
                base = s.rsplit("_held_out", 1)[0]
                split_of.setdefault(base, split_of[s])
        except (ValueError, OSError) as exc:
            log.warning("could not read %s: %s", br, exc)

    report = run_report(src, cfg, negative_sessions=tuple(args.negative),
                        contaminated=contaminated, limit_per_session=args.limit,
                        out_path=out, backend=args.backend, weights=args.weights,
                        device=args.device or "auto", conf=args.conf, batch=args.batch,
                        split_of=split_of,
                        heldout_ranges=_ranges(args.negative_heldout),
                        session_aliases={k: _ranges([v]) for k, v in
                                         (a.split(":", 1) for a in (args.alias or []))})
    print()
    print(format_table(report))

    if args.compare:
        from .evaluation.session_report import compare

        loaded = {}
        for spec in args.compare:
            name, _, path = spec.partition("=")
            p = Path(path or name)
            if not p.exists():
                log.warning("compare: %s not found", p)
                continue
            loaded[name if path else p.stem] = json.loads(p.read_text(encoding="utf-8"))
        loaded[args.backend if args.backend == "cv" else "model"] = report
        print("\n" + compare(loaded))

    print(f"\nreport -> {out}")
    return 0


def cmd_bench(args) -> int:
    """Measure per-stage latency for every route on real frames."""
    cfg, paths, runs = _bootstrap(args)
    import numpy as np

    from .inference import bench
    from .utils.imageio import imread
    from .utils.paths import list_images

    src = Path(args.src) if args.src else paths.raw_images
    images, jpegs = [], []
    files = list_images(src)[: args.n]
    for p in files:
        img = imread(p)
        if img is not None:
            images.append(img)
            if args.decode:
                jpegs.append(p.read_bytes())
    if not images:
        log.warning("no images in %s -> falling back to synthetic frames", src)
        from .capture.synthetic import make_scene

        rng = np.random.default_rng(0)
        w = int(cfg.get("image.width", 640))
        h = int(cfg.get("image.height", 480))
        images = [make_scene(w, h, np.random.default_rng(int(rng.integers(0, 1 << 30)))).image
                  for _ in range(args.n)]
        jpegs = []
    log.info("benchmarking on %d frames (%dx%d) from %s",
             len(images), images[0].shape[1], images[0].shape[0], src)

    halves = None
    if args.precision:
        halves = [p == "fp16" for p in args.precision]
    bench.run(cfg, images, jpegs=jpegs or None, models=args.models,
              devices=args.devices, out_dir=runs.stage("evaluation"),
              imgszs=args.imgsz or None, yolo_every=args.yolo_every or None,
              halves=halves)
    return 0


def cmd_selftest(args) -> int:
    """Run the test suite (unittest, no pytest required)."""
    import unittest

    tools_dir = Path(__file__).resolve().parent.parent
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))
    loader = unittest.TestLoader()
    suite = loader.discover(str(tools_dir / "tests"), top_level_dir=str(tools_dir))
    runner = unittest.TextTestRunner(verbosity=2 if args.verbose else 1)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


# ---------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="main.py",
        description="bvp - black-object detection / auto-labelling / rectification toolchain "
                    "for the ESP32-S3 UVC camera stream",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
typical order:
  python main.py init
  python main.py collect --duration 120           # record raw frames from udp:8005
  python main.py sample --n 60                    # pick diverse frames to hand-label
  ... label dataset/manual/labels/*.txt ...
  python main.py train-teacher                    # YOLOv8-x  (needs .[train])
  python main.py pseudo-label --weights runs/teacher/weights/best.pt
  python main.py review                           # accept / reject
  python main.py select-hard --n 30               # active learning round
  python main.py build-dataset
  python main.py train-student                    # YOLOv8-m
  python main.py evaluate --backends cv yolo --weights runs/student/weights/best.pt
  python main.py infer --backend cv --stream      # live

no hand labels yet? bootstrap the network straight off the OpenCV baseline:
  python main.py bootstrap-labels                 # CV -> YOLO labels + sidecars
                                                  #   (drops its MISSES, never
                                                  #    writes them as negatives)
  python main.py build-dataset --include-pseudo --pseudo-tiers high mid --no-manual
  python main.py train-two-stage --tag high       # freeze backbone, then fine-tune
  python main.py session-report --backend yolo --weights ../weights/high_best.pt \\
                --compare cv=../runs/evaluation/sr_cv.json

then let the TEACHER relabel and train the small model that ships:
  python main.py bootstrap-labels --backend yolo --weights ../weights/highmid_best.pt
  python main.py build-dataset --include-pseudo --pseudo-tiers high mid --no-manual
  python main.py train-student --tag t_highmid    # YOLOv8-m, single schedule
  python main.py validate --weights ../weights/student_t_highmid.pt --split test
  python main.py evaluate --backends cv yolo --weights ../weights/student_t_highmid.pt \\
                --budget-ms 41
  python main.py infer --backend yolo --weights ../weights/student_t_highmid.pt \\
                --stream --show

no hardware / no torch? this works with only opencv+numpy:
  python main.py synth --n 120 --with-labels
  python main.py baseline
  python main.py evaluate --synthetic --backends cv
  python main.py selftest
""",
    )
    sub = p.add_subparsers(dest="command", required=True)

    _common(sub.add_parser("init", help="create the dataset/runs directory tree")).set_defaults(func=cmd_init)
    _common(sub.add_parser("info", help="show paths, counts and optional dependency status")).set_defaults(func=cmd_info)

    sp = _common(sub.add_parser("collect", help="receive MJPEG over UDP:8005 and save frames"))
    sp.add_argument("--host", default=None)
    sp.add_argument("--port", type=int, default=None)
    sp.add_argument("--duration", type=float, default=None, help="seconds (0 = until Ctrl-C)")
    sp.add_argument("--max-frames", type=int, default=None)
    sp.add_argument("--every", type=int, default=None, help="keep 1 of every N frames")
    sp.add_argument("--session", default=None)
    sp.add_argument("--format", default=None, choices=["jpg", "png", "raw"])
    sp.add_argument("--preview", action="store_true")
    sp.set_defaults(func=cmd_collect)

    sp = _common(sub.add_parser("synth", help="generate synthetic frames (no hardware needed)"))
    sp.add_argument("--n", type=int, default=120)
    sp.add_argument("--sessions", type=int, default=3)
    sp.add_argument("--session", default=None)
    sp.add_argument("--with-labels", action="store_true", help="also write ground-truth manual labels")
    sp.set_defaults(func=cmd_synth)

    sp = _common(sub.add_parser("sample", help="diversity-sample the initial hand-label set"))
    sp.add_argument("--src", default=None)
    sp.add_argument("--n", type=int, default=None, help="how many frames (30-100, default 60)")
    sp.add_argument("--dry-run", action="store_true")
    sp.set_defaults(func=cmd_sample)

    sp = _common(sub.add_parser("train-teacher", help="train the YOLOv8-x/l teacher"))
    sp.add_argument("--model", default=None)
    sp.add_argument("--data", default=None)
    sp.add_argument("--device", default=None, help="auto | cpu | cuda | cuda:0 | 0")
    sp.add_argument("--batch", type=int, default=None, help="lower this on CUDA OOM")
    sp.add_argument("--resume", action="store_true")
    sp.set_defaults(func=cmd_train_teacher)

    sp = _common(sub.add_parser(
        "train-two-stage",
        help="stage 1: frozen backbone (feature extraction) -> stage 2: full fine-tune"))
    sp.add_argument("--model", default=None, help="starting weights (default two_stage.model)")
    sp.add_argument("--data", default=None, help="dataset.yaml (default dataset/final)")
    sp.add_argument("--tag", default="teacher", help="run name prefix under runs/teacher/")
    sp.add_argument("--stages", nargs="*", type=int, default=None, choices=[1, 2],
                    help="which stages to run (default: 1 2)")
    sp.add_argument("--overwrite-weights", action="store_true",
                    help="allow replacing an existing weights/<tag>_best.pt")
    sp.add_argument("--device", default=None, help="auto | cpu | cuda | cuda:0 | 0")
    sp.add_argument("--batch", type=int, default=None)
    sp.set_defaults(func=cmd_train_two_stage)

    sp = _common(sub.add_parser("pseudo-label", help="auto-label the raw pool"))
    sp.add_argument("--src", default=None)
    sp.add_argument("--backend", default="yolo", choices=["yolo", "cv"])
    sp.add_argument("--weights", default=None)
    sp.add_argument("--limit", type=int, default=0)
    sp.add_argument("--sam", dest="sam", action="store_true", default=None)
    sp.add_argument("--no-sam", dest="sam", action="store_false")
    sp.add_argument("--no-preview", action="store_true")
    sp.add_argument("--segment", action="store_true", help="write polygon (segment) labels")
    sp.add_argument("--device", default=None, help="auto | cpu | cuda | cuda:0 | 0")
    sp.add_argument("--batch", type=int, default=None, help="images per GPU forward pass")
    sp.set_defaults(func=cmd_pseudo_label)

    sp = _common(sub.add_parser(
        "bootstrap-labels",
        help="OpenCV baseline -> YOLO labels (drops its misses, never fakes negatives)"))
    sp.add_argument("--src", default=None)
    sp.add_argument("--negative", nargs="*", default=["s07_negative"],
                    help="sessions VERIFIED to contain no target")
    sp.add_argument("--contaminated", nargs="*", default=["s07_negative=31-53"],
                    metavar="SESS=A-B", help="frame ranges mislabelled as negative")
    sp.add_argument("--exclude", nargs="*", default=None, help="session names to skip entirely")
    sp.add_argument("--positive-ranges", nargs="*", default=None, metavar="SESS=A-B",
                    help="frame ranges inside a NEGATIVE session that DO contain the target "
                         "and should be labelled as positives instead of skipped")
    sp.add_argument("--limit", type=int, default=0, help="max frames per session")
    sp.add_argument("--preview", action="store_true", help="write sampled annotated previews")
    sp.add_argument("--backend", default="cv", choices=["cv", "yolo", "union"],
                    help="cv = OpenCV baseline (round 1); yolo = a trained teacher "
                         "(round 2 -- labels the frames OpenCV missed); union = both, "
                         "merged by IoU (they fail on different frames)")
    sp.add_argument("--weights", default=None, help="teacher weights, for --backend yolo")
    sp.add_argument("--device", default=None, help="auto | cpu | cuda | cuda:0 | 0")
    sp.add_argument("--conf", type=float, default=None,
                    help="teacher accept threshold (default bootstrap.teacher_conf)")
    sp.add_argument("--batch", type=int, default=None, help="images per GPU forward pass")
    sp.add_argument("--retier", action="store_true",
                    help="re-apply the tier thresholds from the sidecars, no detection rerun")
    sp.set_defaults(func=cmd_bootstrap_labels)

    sp = _common(sub.add_parser("review", help="human review GUI for pseudo labels"))
    sp.add_argument("--start", type=int, default=0)
    sp.add_argument("--include-accepted", action="store_true")
    sp.add_argument("--promote-accepted", action="store_true",
                    help="copy auto-accepted items into reviewed/ without opening the GUI")
    sp.add_argument("--export-contact-sheet", default=None, metavar="OUT.jpg",
                    help="headless fallback: write one big JPEG of the queue")
    sp.add_argument("--decide", action="append", default=[], metavar="IDX=DECISION",
                    help='headless decisions, e.g. --decide "0,2-5=accept"')
    sp.set_defaults(func=cmd_review)

    sp = _common(sub.add_parser("select-hard", help="active learning: pick the next frames to label"))
    sp.add_argument("--n", type=int, default=None)
    sp.set_defaults(func=cmd_select_hard)

    sp = _common(sub.add_parser("build-dataset", help="validate + session-grouped train/val/test split"))
    sp.add_argument("--include-pseudo", action="store_true",
                    help="also use un-reviewed pseudo labels (lower quality)")
    sp.add_argument("--pseudo-tiers", nargs="*", default=None, choices=["high", "mid", "low"],
                    help="confidence tiers of pseudo labels to accept "
                         "(verified negatives are always kept)")
    sp.add_argument("--no-manual", action="store_true",
                    help="skip dataset/manual entirely (use when it is sampled but unlabelled)")
    sp.add_argument("--allow-empty-manual", action="store_true",
                    help="import a manual set whose labels are all empty (they are then "
                         "treated as verified negatives -- almost never what you want)")
    sp.add_argument("--final-dir", default=None,
                    help="write the assembled dataset here instead of dataset/final "
                         "(lets one pool feed several ablation variants)")
    sp.add_argument("--dry-run", action="store_true")
    sp.set_defaults(func=cmd_build_dataset)

    sp = _common(sub.add_parser("train-student", help="train the deployed YOLOv8-m"))
    sp.add_argument("--model", default=None)
    sp.add_argument("--data", default=None)
    sp.add_argument("--tag", default="student", help="run name suffix under runs/student/")
    sp.add_argument("--freeze", type=int, default=None,
                    help="freeze the first N modules (10 = the backbone); default: train all")
    sp.add_argument("--augment-preset", default=None,
                    help="augment_presets entry from the config, e.g. minimal | anti_shortcut")
    sp.add_argument("--overwrite-weights", action="store_true",
                    help="allow replacing an existing weights/student_<tag>.pt "
                         "(refused by default so a tag collision cannot destroy a checkpoint)")
    sp.add_argument("--device", default=None, help="auto | cpu | cuda | cuda:0 | 0")
    sp.add_argument("--batch", type=int, default=None, help="lower this on CUDA OOM")
    sp.add_argument("--resume", action="store_true")
    sp.set_defaults(func=cmd_train_student)

    sp = _common(sub.add_parser(
        "validate", help="P / R / mAP50 / mAP50-95 + confusion matrix + PR curve on a split"))
    sp.add_argument("--weights", required=True)
    sp.add_argument("--data", default=None, help="dataset.yaml (default dataset/final)")
    sp.add_argument("--split", default="test", choices=["train", "val", "test"])
    sp.add_argument("--device", default=None, help="auto | cpu | cuda | cuda:0 | 0")
    sp.add_argument("--out", default=None, help="also copy metrics.json here")
    sp.set_defaults(func=cmd_validate)

    sp = _common(sub.add_parser("distill", help="teacher -> student knowledge distillation (optional)"))
    sp.add_argument("--teacher", required=True)
    sp.add_argument("--model", default=None)
    sp.add_argument("--mode", default="soft-label", choices=["soft-label", "feature"])
    sp.add_argument("--limit", type=int, default=0)
    sp.set_defaults(func=cmd_distill)

    sp = _common(sub.add_parser("evaluate", help="end-to-end success rates + latency budget"))
    sp.add_argument("--backends", nargs="+", default=["cv"], choices=["cv", "yolo"])
    sp.add_argument("--weights", default=None)
    sp.add_argument("--split", default="test", choices=["train", "val", "test"])
    sp.add_argument("--images", default=None)
    sp.add_argument("--labels", default=None)
    sp.add_argument("--synthetic", action="store_true", help="evaluate on generated ground truth")
    sp.add_argument("--n", type=int, default=60, help="synthetic scene count")
    sp.add_argument("--limit", type=int, default=0)
    sp.add_argument("--device", default=None, help="auto | cpu | cuda | cuda:0 | 0")
    sp.add_argument("--precision", default=None, choices=["fp32", "fp16"],
                    help="default: fp16 on CUDA, fp32 on CPU")
    sp.add_argument("--budget-ms", type=float, default=1000.0 / 15.0,
                    help="per-frame latency budget (default 66.7 ms = 15 fps)")
    sp.set_defaults(func=cmd_evaluate)

    sp = _common(sub.add_parser("baseline", help="pure-OpenCV baseline over a folder"))
    sp.add_argument("--src", default=None)
    sp.add_argument("--out", default=None)
    sp.add_argument("--limit", type=int, default=0)
    sp.set_defaults(func=cmd_baseline)

    sp = _common(sub.add_parser("infer", help="deployed pipeline: detect -> corners -> rectify"))
    sp.add_argument("--backend", default="cv", choices=["cv", "yolo"])
    sp.add_argument("--weights", default=None)
    sp.add_argument("--src", default=None)
    sp.add_argument("--out", default=None)
    sp.add_argument("--stream", action="store_true", help="run live off udp:8005")
    sp.add_argument("--port", type=int, default=None)
    sp.add_argument("--show", action="store_true")
    sp.add_argument("--save-every", type=int, default=0,
                    help="save every Nth annotated frame (tagged _hit / _miss)")
    sp.add_argument("--save-stats", default=None, metavar="OUT.json",
                    help="write the exit summary as JSON so two sessions can be diffed")
    sp.add_argument("--idle-timeout", type=float, default=10.0,
                    help="stop after this many seconds with no datagram (0 = wait forever)")
    sp.add_argument("--limit", type=int, default=0)
    sp.add_argument("--device", default=None, help="auto | cpu | cuda | cuda:0 | 0")
    sp.add_argument("--precision", default=None, choices=["fp32", "fp16"])
    sp.add_argument("--budget-ms", type=float, default=1000.0 / 15.0)
    sp.set_defaults(func=cmd_infer)

    sp = _common(sub.add_parser("quality", help="frame blur / exposure / plausible-target report"))
    sp.add_argument("--src", default=None)
    sp.add_argument("--out", default=None)
    sp.add_argument("--limit", type=int, default=0)
    sp.add_argument("--exclude", nargs="*", default=None, help="session names to skip")
    sp.add_argument("--no-candidate", action="store_true", help="skip the (slow) candidate search")
    sp.set_defaults(func=cmd_quality)

    sp = _common(sub.add_parser("session-report",
                                help="detection rate per session, raw AND quality-gated denominators"))
    sp.add_argument("--src", default=None)
    sp.add_argument("--out", default=None)
    sp.add_argument("--limit", type=int, default=0, help="max frames per session")
    sp.add_argument("--negative", nargs="*", default=["s07_negative"])
    sp.add_argument("--contaminated", nargs="*", default=["s07_negative=31-53"],
                    metavar="SESS=A-B", help="frame ranges mislabelled as negative")
    sp.add_argument("--backend", default="cv", choices=["cv", "yolo"],
                    help="identical code path for both, so a difference is attributable")
    sp.add_argument("--weights", default=None, help="required for --backend yolo")
    sp.add_argument("--device", default=None, help="auto | cpu | cuda | cuda:0 | 0")
    sp.add_argument("--conf", type=float, default=None,
                    help="YOLO confidence threshold (default inference.confidence)")
    sp.add_argument("--batch", type=int, default=16, help="images per GPU forward pass")
    sp.add_argument("--alias", nargs="*", default=None, metavar="NAME:SESS=A-B",
                    help="report a frame range as its own session, e.g. "
                         "'s07_wood_desk:s07_negative=31-53' (the out-of-domain frames)")
    sp.add_argument("--negative-heldout", nargs="*", default=["s07_negative=0-30"],
                    metavar="SESS=A-B",
                    help="negative frame ranges kept OUT of training; their false-positive "
                         "rate is the only honest one (must match dataset.group_ranges)")
    sp.add_argument("--build-report", default=None,
                    help="build_report.json to read the train/val/test session split from")
    sp.add_argument("--compare", nargs="*", default=None, metavar="NAME=REPORT.json",
                    help="print a side-by-side table against earlier reports")
    sp.set_defaults(func=cmd_session_report)

    sp = _common(sub.add_parser("bench", help="per-stage latency: OpenCV vs YOLO, against the fps budget"))
    sp.add_argument("--src", default=None, help="folder of real frames (default dataset/raw/images)")
    sp.add_argument("--n", type=int, default=100)
    sp.add_argument("--models", nargs="*", default=[], metavar="W",
                    help="e.g. yolov8m.pt yolov8s.pt yolov8n.pt or a path to best.pt")
    sp.add_argument("--devices", nargs="*", default=["auto"],
                    help="auto cpu cuda cuda:0 0 ... (default: auto)")
    sp.add_argument("--precision", nargs="*", default=[], choices=["fp32", "fp16"],
                    help="default: both on CUDA, fp32 only on CPU")
    sp.add_argument("--decode", action="store_true", help="include JPEG decode in the timing")
    sp.add_argument("--imgsz", nargs="*", type=int, default=[], help="also test reduced input sizes")
    sp.add_argument("--yolo-every", nargs="*", type=int, default=[], metavar="N",
                    help="hybrid fallback: run YOLO every N frames, OpenCV tracking in between")
    sp.set_defaults(func=cmd_bench)

    sp = _common(sub.add_parser("selftest", help="run the unit tests"))
    sp.add_argument("--verbose", action="store_true")
    sp.set_defaults(func=cmd_selftest)

    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except FileNotFoundError as exc:
        log.error("%s", exc)
        return 1
    except RuntimeError as exc:
        # data-integrity refusals (e.g. an unlabelled manual set) are a normal
        # outcome with an actionable message, not a crash to dump a stack for
        log.error("%s", exc)
        return 1
    except Exception as exc:
        from .utils.lazy import MissingDependency

        if isinstance(exc, MissingDependency):
            log.error("%s", exc)
            return 3
        raise


if __name__ == "__main__":
    raise SystemExit(main())
