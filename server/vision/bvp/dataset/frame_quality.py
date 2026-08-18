"""Frame quality / validity assessment.

Why this exists
---------------
Detection rates were first reported over *every* captured frame. That
denominator is wrong: the footage is hand-held, and a large fraction of frames
are motion-blurred, or the target left the frame entirely. Scoring a detector
against frames where no human could find the target measures the photographer,
not the algorithm.

This module produces the honest denominator, and doubles as the data-cleaning
gate before any training set is built -- blurred or empty frames poison a
training set, and they waste the human's limited annotation budget.

Signals
-------
``blur``      variance of the Laplacian. The standard no-reference sharpness
              measure: a sharp image has strong second derivatives everywhere,
              a blurred one does not. Reported both raw and normalised by
              contrast, because a low-contrast *sharp* frame also has a low
              raw score.
``exposure``  mean / median / percentile spread + clipping fractions, to catch
              blown-out and crushed frames.
``candidate`` a deliberately *loose* dark-quadrilateral search. With no ground
              truth this can only say "something target-shaped is plausibly
              here", which is exactly what is needed to separate "the detector
              missed it" from "there was nothing to miss".

Nothing here decides thresholds on its own -- see :func:`suggest_thresholds`,
which derives them from the observed distribution, and the README for the
values actually chosen and why.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

import cv2
import numpy as np
from tqdm import tqdm

from ..utils.imageio import imread, to_gray
from ..utils.logging_utils import get_logger
from ..utils.paths import list_images

log = get_logger("bvp.quality")

# Sessions recorded while validating the capture path -- an empty desk, no
# target ever present. Excluded from every dataset statistic by default.
CAPTURE_TEST_SESSIONS = (
    "20260807_195549", "balancetest", "racetest1", "racetest2",
    "realtest2", "smoketest", "isolationtest",
)

DEFAULT_QUALITY: dict = {
    # Blur threshold chosen from the measured distribution over the 1378 real
    # frames PLUS a visual spot check of each decile band (see README).
    #
    # Deliberately low. Otsu on the log-distribution proposes 110 (~= the
    # median), but the spot check shows that would be badly wrong: Laplacian
    # variance is confounded by scene clutter, not just focus. A visibly
    # motion-smeared frame full of boxes and chair legs scores 112, while a
    # clean, perfectly readable frame of the board on plain floor scores 60.
    # So this is used only to drop genuinely destroyed frames (~5%), and the
    # real validity signal is `has_candidate`.
    "blur_min": 45.0,            # ~= p5 of the observed distribution
    "blur_warn": 80.0,           # ~= p22; usable but degraded
    "min_mean_gray": 25,         # near-black frame (lens covered)
    "max_mean_gray": 235,        # blown out
    "max_clipped_frac": 0.35,    # fraction at 0 or 255
    "downscale": 1.0,            # analyse at this scale (1.0 = native)
    # loose candidate search
    "cand_min_area_frac": 0.0015,
    "cand_max_area_frac": 0.45,
    "cand_min_rectangularity": 0.62,
    "cand_min_aspect": 0.40,
    "cand_block": 61,
    "cand_C": 8,
    "cand_max_darker": -6.0,     # candidate must be at least this much darker
}


@dataclass
class FrameQuality:
    file: str
    session: str = ""
    width: int = 0
    height: int = 0
    blur: float = 0.0
    blur_norm: float = 0.0
    mean_gray: float = 0.0
    median_gray: float = 0.0
    std_gray: float = 0.0
    p5: float = 0.0
    p95: float = 0.0
    clipped_frac: float = 0.0
    has_candidate: bool = False
    candidate_score: float = 0.0
    candidate_bbox: list | None = None
    candidate_darker_by: float = 0.0
    sharp: bool = True
    exposed: bool = True
    usable: bool = False
    reasons: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------- blur
def blur_score(gray: np.ndarray) -> float:
    """Variance of the Laplacian -- higher is sharper."""
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def normalised_blur(gray: np.ndarray) -> float:
    """Laplacian variance divided by intensity variance.

    A flat, low-contrast but perfectly focused frame has a small raw Laplacian
    variance and would be mislabelled as blurred. Dividing by the global
    intensity variance separates "no detail" from "no contrast".
    """
    v = float(gray.var())
    return float(blur_score(gray) / v) if v > 1e-6 else 0.0


# ---------------------------------------------------------------- candidate
def find_loose_candidate(image: np.ndarray, cfg: dict | None = None) -> tuple[bool, float, list | None, float]:
    """Very permissive dark-quadrilateral search.

    This is *not* the detector -- it is intentionally far looser, so that a
    frame is only called "empty" when even a generous search finds nothing.
    Uses adaptive thresholding because the scene has no usable global level.
    """
    c = {**DEFAULT_QUALITY, **(cfg or {})}
    gray = to_gray(image)
    h, w = gray.shape[:2]
    area_img = float(h * w)

    blur_k = cv2.GaussianBlur(gray, (5, 5), 0)
    block = int(c["cand_block"]) | 1
    binary = cv2.adaptiveThreshold(
        blur_k, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV,
        block, float(c["cand_C"]),
    )
    binary = cv2.morphologyEx(binary, cv2.MORPH_CLOSE,
                              cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11)))
    binary = cv2.morphologyEx(binary, cv2.MORPH_OPEN,
                              cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))

    found = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    contours = found[0] if len(found) == 2 else found[1]

    best = (False, 0.0, None, 0.0)
    for cnt in contours:
        area = float(cv2.contourArea(cnt))
        if area < float(c["cand_min_area_frac"]) * area_img:
            continue
        if area > float(c["cand_max_area_frac"]) * area_img:
            continue
        rect = cv2.minAreaRect(cnt)
        rw, rh = rect[1]
        if rw <= 0 or rh <= 0:
            continue
        rectangularity = area / (rw * rh)
        if rectangularity < float(c["cand_min_rectangularity"]):
            continue
        aspect = min(rw, rh) / max(rw, rh)
        if aspect < float(c["cand_min_aspect"]):
            continue

        mask = np.zeros(gray.shape, np.uint8)
        cv2.drawContours(mask, [cnt], -1, 255, cv2.FILLED)
        inside = float(gray[mask > 0].mean())
        k = 25
        ring = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))) > 0
        ring &= mask == 0
        if not ring.any():
            continue
        outside = float(gray[ring].mean())
        darker_by = inside - outside          # negative == darker than context
        if darker_by > float(c["cand_max_darker"]):
            continue

        score = float(np.clip(
            0.5 * rectangularity + 0.25 * aspect + 0.25 * np.clip(-darker_by / 40.0, 0, 1), 0, 1))
        if score > best[1]:
            x, y, bw, bh = cv2.boundingRect(cnt)
            best = (True, score, [int(x), int(y), int(bw), int(bh)], darker_by)
    return best


# ------------------------------------------------------------------ assess
def assess_image(image: np.ndarray, cfg: dict | None = None, name: str = "",
                 session: str = "", want_candidate: bool = True) -> FrameQuality:
    c = {**DEFAULT_QUALITY, **(cfg or {})}
    scale = float(c.get("downscale", 1.0))
    if scale != 1.0:
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    gray = to_gray(image)
    h, w = gray.shape[:2]

    q = FrameQuality(file=name, session=session, width=w, height=h)
    q.blur = blur_score(gray)
    q.blur_norm = normalised_blur(gray)
    q.mean_gray = float(gray.mean())
    q.median_gray = float(np.median(gray))
    q.std_gray = float(gray.std())
    q.p5 = float(np.percentile(gray, 5))
    q.p95 = float(np.percentile(gray, 95))
    q.clipped_frac = float(((gray <= 2) | (gray >= 253)).mean())

    q.sharp = q.blur >= float(c["blur_min"])
    if not q.sharp:
        q.reasons.append(f"blurred (laplacian var {q.blur:.0f} < {c['blur_min']})")

    q.exposed = (
        float(c["min_mean_gray"]) <= q.mean_gray <= float(c["max_mean_gray"])
        and q.clipped_frac <= float(c["max_clipped_frac"])
    )
    if not q.exposed:
        q.reasons.append(
            f"exposure (mean {q.mean_gray:.0f}, clipped {q.clipped_frac:.0%})")

    if want_candidate:
        ok, score, bbox, darker = find_loose_candidate(image, c)
        q.has_candidate, q.candidate_score = ok, score
        q.candidate_bbox, q.candidate_darker_by = bbox, darker
        if not ok:
            q.reasons.append("no dark quadrilateral candidate anywhere in frame")

    q.usable = q.sharp and q.exposed and (q.has_candidate or not want_candidate)
    return q


def assess_directory(
    images_dir: str | Path,
    cfg: dict | None = None,
    exclude_sessions: tuple = CAPTURE_TEST_SESSIONS,
    include_sessions: tuple | None = None,
    limit: int = 0,
    want_candidate: bool = True,
) -> dict:
    """Assess every frame and summarise per session."""
    from ..capture.udp_receiver import session_of

    files = list_images(images_dir)
    if exclude_sessions:
        files = [f for f in files if session_of(f.name) not in exclude_sessions]
    if include_sessions:
        files = [f for f in files if session_of(f.name) in include_sessions]
    if limit:
        files = files[: int(limit)]
    if not files:
        raise FileNotFoundError(f"no images to assess in {images_dir}")

    frames: list[FrameQuality] = []
    for p in tqdm(files, desc="frame quality", unit="img"):
        img = imread(p)
        if img is None:
            log.warning("unreadable: %s", p)
            continue
        frames.append(assess_image(img, cfg, name=p.name, session=session_of(p.name),
                                   want_candidate=want_candidate))

    return {"frames": [f.as_dict() for f in frames], "summary": summarise(frames)}


def summarise(frames: list[FrameQuality]) -> dict:
    if not frames:
        return {}
    blur = np.array([f.blur for f in frames])
    by_session: dict[str, list[FrameQuality]] = {}
    for f in frames:
        by_session.setdefault(f.session, []).append(f)

    def block(items: list[FrameQuality]) -> dict:
        b = np.array([i.blur for i in items])
        return {
            "n": len(items),
            "n_sharp": int(sum(i.sharp for i in items)),
            "n_exposed": int(sum(i.exposed for i in items)),
            "n_candidate": int(sum(i.has_candidate for i in items)),
            "n_usable": int(sum(i.usable for i in items)),
            "usable_frac": round(float(sum(i.usable for i in items) / len(items)), 4),
            "blur_percentiles": {
                str(p): round(float(np.percentile(b, p)), 1)
                for p in (1, 5, 10, 25, 50, 75, 90, 95, 99)
            },
            "mean_gray_median": round(float(np.median([i.mean_gray for i in items])), 1),
        }

    return {
        "n_total": len(frames),
        "n_usable": int(sum(f.usable for f in frames)),
        "overall": block(frames),
        "blur_percentiles_all": {
            str(p): round(float(np.percentile(blur, p)), 1)
            for p in (1, 5, 10, 25, 50, 75, 90, 95, 99)
        },
        "per_session": {s: block(v) for s, v in sorted(by_session.items())},
    }


def suggest_thresholds(frames: list[FrameQuality] | list[dict]) -> dict:
    """Derive candidate blur cut-offs from the observed distribution.

    Three independent proposals so the choice is an informed one rather than a
    guess; the value actually shipped is documented in the README after visual
    spot checks.
    """
    vals = np.array([f["blur"] if isinstance(f, dict) else f.blur for f in frames], dtype=float)
    vals = vals[np.isfinite(vals) & (vals > 0)]
    out: dict = {
        "n": int(vals.size),
        "percentile_10": round(float(np.percentile(vals, 10)), 1),
        "percentile_20": round(float(np.percentile(vals, 20)), 1),
        "percentile_25": round(float(np.percentile(vals, 25)), 1),
        "median": round(float(np.median(vals)), 1),
    }
    # Otsu on the log-distribution: blur scores are heavy tailed, and the
    # sharp/blurred split is far more bimodal in log space.
    logv = np.log10(vals)
    hist_vals = np.clip(((logv - logv.min()) / max(1e-9, logv.max() - logv.min()) * 255), 0, 255)
    thr, _ = cv2.threshold(hist_vals.astype(np.uint8), 0, 255,
                           cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    otsu_log = logv.min() + (thr / 255.0) * (logv.max() - logv.min())
    out["otsu_log"] = round(float(10 ** otsu_log), 1)
    return out


def write_report(result: dict, out_path: str | Path) -> Path:
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(result)
    payload["suggested_blur_thresholds"] = suggest_thresholds(result["frames"])
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("frame quality report -> %s", p)
    return p


def usable_files(report: dict | str | Path, require_candidate: bool = True) -> set:
    """File names that passed the quality gate (for sampling / dataset builds)."""
    if isinstance(report, (str, Path)):
        report = json.loads(Path(report).read_text(encoding="utf-8"))
    out = set()
    for f in report["frames"]:
        if f["sharp"] and f["exposed"] and (f["has_candidate"] or not require_candidate):
            out.add(f["file"])
    return out
