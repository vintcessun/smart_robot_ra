# bvp — host-side vision toolchain for the ESP32-S3 UVC camera

Detect a **black, high-contrast, roughly rectangular** object in the camera
stream of this repo, extract its four corners, and rectify it to a
fronto-parallel view — plus the whole offline data pipeline that produces the
training set with only a few dozen hand labels.

Everything here is **PC-side Python**. The firmware in `src/` is untouched.

```
 ESP32-S3 (src/main.cpp)                 this directory
 ────────────────────────                ─────────────
 UVC frame → usb_camera_frame_cb()
           → LightUDP::send()  ──UDP:8005──►  collect → dataset/raw
                                              sample  → hand-label 50–80
                                              teacher → pseudo-label → SAM
                                              review  → active learning
                                              build   → train student
                                              infer   → corners → rectify
```

---

# Round 2 — bootstrapping a big model from OpenCV labels

The user's verdict on the live OpenCV preview was *"looks alright, OK in the
OpenCV case, but it still misrecognises things sometimes"* — plus a specific
geometric complaint: **three corners land right and the fourth does not.**

> ### Result, up front
>
> A YOLOv8-x trained **only on labels the OpenCV baseline produced** beats that
> baseline on data neither of them was tuned on:
>
> | on held-out sessions | OpenCV baseline | shipped model |
> |---|---:|---:|
> | detection rate | 80.8 % | **90.3 %** |
> | false positives | 12.9 % (4/31) | **0.0 %** (0/31) |
> | `s03_perspective` (the 44 % hole) | 43.8 % | **98.2 %** |
> | latency, 640×480, RTX 4060 | 2–3 ms | 25.9 ms (23.7 fps sustained) |
>
> **Run it:**
>
> ```bash
> cd tools && uv run --no-sync python main.py infer --backend yolo \
>     --weights ../weights/highmid_best.pt --stream --show
> ```
>
> Close the OpenCV preview first — [two processes cannot share
> udp:8005](#two-processes-cannot-share-udp8005). Both backends print the same
> exit summary, so the two can be compared with numbers.

This round does four things about that, in the order their evidence justifies:

| # | change | what it measurably fixed | what it did **not** fix |
|---|---|---|---|
| 1 | [Fit the four edges, don't pick corners](#1-the-fourth-corner) | corner error on synthetic ground truth **2.92 px → 0.81 px** | detection rate: **unchanged, to the frame** |
| 2 | [Reconstruct a corner that is genuinely gone](#2-reconstructing-a-corner-that-is-really-gone) | exact under affine; exact under perspective *given the grid* | it almost never has to fire — see below |
| 3 | [Bootstrap YOLO labels from OpenCV](#3-bootstrapping-labels-without-inventing-negatives) | 986 labelled frames, **zero fabricated negatives** | the perspective blind spot is inherited |
| 4 | [Two-stage training + confidence tiers](#6-two-stage-training) | see [the results](#did-the-network-beat-the-detector-that-taught-it) | — |

---

## 1. The fourth corner

`approxPolyDP` and `minAreaRect` both place each corner at, or next to, a
**single extreme contour pixel**. One shadow, one specular highlight, one
occluding finger at one corner and that corner moves while the other three stay
put — so the quad shears. That is exactly the reported symptom, and it is a
property of the algorithm, not of the footage.

The fix is the standard robust construction, in `bvp/vision/quadfit.py`:

1. split the **dense** contour (`CHAIN_APPROX_NONE` — `SIMPLE` compresses a
   straight run to two points and leaves nothing to fit) into four arcs at the
   seed corners;
2. **trim 18 % off both ends of every arc**: the pixels beside a corner are the
   rounded / bevelled / shadow-eaten ones *and* they sit at the end of the lever
   arm, so they do the most damage per pixel;
3. fit each trimmed arc with a **robust loss** (`cv2.fitLine`, Huber) so a run of
   outliers cannot drag the line the way least squares would;
4. intersect adjacent lines.

Each corner is then decided by hundreds of pixels spread over two whole edges
instead of by one pixel. Measured against **known synthetic ground truth**
(`scene_catalogue`, mean corner error in px, lower is better):

| scene | edge fit | old (approxPolyDP / minAreaRect) | gain |
|---|---:|---:|---:|
| rot000 | **0.36** | 0.89 | +0.53 |
| rot015 | **0.41** | 0.80 | +0.39 |
| rot030 | **0.67** | 0.98 | +0.31 |
| rot045 | **0.92** | 1.09 | +0.17 |
| rot060 | **0.65** | 1.36 | +0.71 |
| rot090 | **0.49** | 0.51 | +0.02 |
| persp | **0.55** | 1.00 | +0.45 |
| small | **0.24** | 0.99 | +0.75 |
| dark_bg | **3.26** | 13.49 | **+10.22** |
| distractors | **0.54** | 8.10 | **+7.55** |
| **mean** | **0.81** | **2.92** | **+2.11** |

The two degraded scenes are where it matters: those are the ones whose masks are
ragged, and they are the ones that used to lose a corner.

### …and the honest half of that result

**Edge fitting changed the detection rate by exactly zero.** Re-running
`session-report` on all 1355 real frames after the change reproduces the previous
numbers *bit for bit* in every session:

```
s01_pos 91.1%  s02_rotate 87.6%  s03_perspective 43.8%  s04_light 89.1%
s05_distractor 95.0%  s06_hard 70.6%   POSITIVE TOTAL 80.0%   FP 12.2%
```

That is not a disappointment, it is the correct outcome, and it localises the
problem: whether a candidate is *accepted* is decided by contour metrics
(rectangularity, extent, solidity, interior structure, photometry) before corner
extraction ever runs. Edge fitting only decides *where the corners are* on
candidates that already passed. So:

* the "fourth corner is wrong" complaint is a **corner-extraction** bug → fixed;
* `s03_perspective` at 44 % is a **detection** bug → untouched by this, and the
  reason the neural network exists.

Every corner now also carries a **confidence** and a **source**
(`fitted` / `affine` / `vanishing` / `seed`), derived from the two adjacent
edges' inlier fraction, their support in pixels, and the conditioning of their
intersection (near-parallel edges give an ill-conditioned corner). On a clean
quad this is 1.00; on a circle — a shape with no straight edges at all — it
reports 0.56 rather than pretending. There is a test asserting exactly that,
because a confidence that is always high is decoration.

Disable with `--set corners.edge_fit=false` to reproduce the old behaviour.

---

## 2. Reconstructing a corner that is really gone

Sometimes an edge is genuinely absent (occluded, out of frame) and no amount of
fitting recovers it. Then the corner has to be *reconstructed from the other
three*, and it is worth being precise about what is and is not possible.

**Affine camera — exact.** For cyclic corners `P0 P1 P2 P3` of a parallelogram
the diagonals bisect each other, so

```
P3 = P0 + P2 - P1          (in general: P_k = P_{k-1} + P_{k+1} - P_{k+2})
```

This is an **identity**, not an approximation — a square under any affine camera
is a parallelogram. `tests/test_quadfit.py` asserts it to 1e-9 over 20 random
parallelograms and 20 random affine warps of a square.

**Full perspective — three points are not enough.** A homography has 8 degrees of
freedom; each point correspondence gives 2 equations. Three correspondences give
6, leaving a **2-parameter family** of possible fourth points. There is no way
around this with three points alone. The test suite proves it constructively by
building two different homographies that agree on three corners and disagree on
the fourth by >20 px.

**What rescues it here is the target itself.** The board is a 3×3 grid, so its
interior carries two families of parallel lines. Under perspective each family
meets at a **vanishing point**, and those two points supply exactly the missing
constraints:

```
P_k = line(P_{k-1}, V_a)  ×  line(P_{k+1}, V_b)
```

where `V_a`, `V_b` are the vanishing points of the two edge families. This is
exact under full perspective. `grid_vanishing_points()` recovers them by running
Canny + `HoughLinesP` inside the (shrunk) quad, assigning each segment to a family
by angle against the quad's own edges, and taking the total-least-squares common
point of each bundle (smallest right singular vector of the stacked line matrix —
which represents a point at infinity gracefully instead of throwing).

Measured on a rendered 3×3 board under a known homography: vanishing points
recovered to 0.08 unit-sphere distance, and **all four corners reconstructed to
< 6 px from the other three** — while the affine formula is worse on every one of
them. In the affine limit both vanishing points go to infinity and the formula
provably collapses back to `P0 + P2 - P1`; that agreement is asserted too.

**How often does this actually fire?** Rarely, and that is the point. On the real
corpus, edge fitting alone resolves all four corners on the overwhelming majority
of accepted detections; completion is a fallback for the single-missing-corner
case and refuses outright when two or more corners are unfittable (returning the
seed quad and saying so, rather than inventing geometry). Priority 1 did the
work; priority 2 exists so the failure mode is *bounded* rather than silent.

```yaml
corners:
  complete_missing: true
  completion: "auto"      # auto | affine | vanishing | off
  affine_tol: 0.10        # parallelism error above which the VP route is used
```

---

## 3. Bootstrapping labels without inventing negatives

`main.py bootstrap-labels` runs the OpenCV baseline over the raw pool and emits
YOLO labels. One decision dominates everything else here.

The baseline recalls **80 %**. So ~20 % of positive frames contain the target and
are missed. If those are written as empty `.txt` files they become **false
negatives**, and the network is explicitly taught to ignore the target on
precisely the frames the classical detector already finds hard. Nothing
downstream catches it: the loss curve looks fine, mAP against the same
pseudo-labels looks fine, and the model is quietly worse.

**So they are discarded.** A frame the detector missed costs recall on that
frame; a frame labelled wrong costs recall everywhere.

Empty labels are written for exactly one thing: frames from a session
**verified** to contain no target — and even then the known-contaminated index
range is excluded rather than trusted.

```
session            frames   used labelled  missed   neg  contam   yield   high   mid   low
------------------------------------------------------------------------------------------
s01_pos               214    214      195      19     0       0   91.1%    191     2     2
s02_rotate            217    217      190      27     0       0   87.6%    188     0     2
s03_perspective       219    219       96     123     0       0   43.8%     95     0     1
s04_light             220    220      196      24     0       0   89.1%    194     0     2
s05_distractor        219    219      208      11     0       0   95.0%    204     2     2
s06_hard              143    143      101      42     0       0   70.6%     95     3     3
s07_negative          146    123        0       0   123      23       -      0     0     0
------------------------------------------------------------------------------------------
TOTAL                1378   1355      986     246   123      23   80.0%    967     7    12
```

* **986** accepted pseudo-label frames
* **246** discarded because OpenCV found nothing — *not* written as empty labels
* **123** verified negative frames (15 of which OpenCV false-positives on — those
  empty labels are the direct supervision against the user's complaint)
* **23** contaminated frames skipped entirely

**Read the `s03_perspective` row as a warning, not a statistic.** It contributes
96 labels out of 219 frames, and those 96 are by construction the *easy* 44 % —
the ones whose trapezoid still passed a rectangularity gate. The pseudo-label set
is therefore not merely sparse under perspective, it is **biased toward mild
perspective**. Any claim that the model "fixed s03" has to survive that.

Two further label-quality choices, both recorded per frame:

* **One box per frame.** The scene contains one board; keeping several boxes on a
  single-object scene teaches the network that clutter is also a target.
* **The label box comes from the fitted quad**, not the contour, whenever all
  four corners were fitted confidently (`bootstrap.quad_bbox_min_conf`). The
  contour box includes morphological bleed; the quad box is the board.

### The trap this caught on the way through

`dataset/manual/` held 70 frames that had been *sampled but never labelled*, and
`sample` pre-creates an empty `.txt` beside every frame it selects. Importing
that set would have declared 70 target-containing frames to be negatives — the
exact failure this whole section is about, arriving through a different door.
`build-dataset` now **refuses** when ≥90 % of a manual set's labels are empty and
tells you the two ways out (`--no-manual`, or `--allow-empty-manual` if you
really did label them all empty). It is a permanent guard, not a one-off.

---

## 4. Confidence, preserved and actually used

A YOLO `.txt` line is `cls cx cy w h` and nothing else. Anything not written
elsewhere is lost, so every frame gets a **sidecar JSON**
(`dataset/pseudo/sidecar/<frame>.json`) carrying the OpenCV score *and the
evidence that produced it*: `rectangularity`, `extent`, `solidity`, `aspect`,
`bright_frac`, `bright_blobs`, `area`, `is_quad`, `n_vertices`,
`border_touch_frac`, `mean_gray`, `std_gray`, `black_ratio`, `ring_mean_gray`,
`contrast`, the bbox, the four corners, **per-corner confidence**, the corner
method and whether any corner was reconstructed.

### Can Ultralytics use a per-box weight directly? No — verified, not assumed

Read from the installed `ultralytics 8.4.116` source:

* `data/utils.py:291` — `assert lb.shape[1] == 5, "labels require 5 columns"`.
  A sixth confidence column does not degrade gracefully, it **aborts the run**.
* `data/dataset.py:217-218` — the loader keeps exactly `cls = lb[:, 0:1]` and
  `bboxes = lb[:, 1:]`. There is no field for anything else.
* `utils/loss.py` `v8DetectionLoss` — the only weighting available is
  `model.class_weights` (per **class**, useless for a single-class problem) and
  the fixed `hyp.box / cls / dfl` gains. Nothing is per-instance.

**So there is no per-box sample weight in Ultralytics.** Implementing one means
forking the loss and the collate path. Rather than build an unstable mechanism,
confidence is used as a **tiered filter**, which is the standard substitute and
costs nothing in stability.

### The tiers are measured, not guessed

Cut-offs come from the score distribution over the 986 real detections, and were
kept only after checking that they actually separate label quality:

| tier | cut | n | rectangularity | solidity | corner confidence |
|---|---|---:|---:|---:|---:|
| low | < 0.80 | 44 | 0.708 | 0.879 | 0.553 |
| mid | 0.80–0.88 | 256 | 0.803 | 0.933 | 0.736 |
| high | ≥ 0.88 | 686 | 0.896 | 0.967 | **1.000** |

The gradient is monotonic in every column, so the score is a real quality signal
here. Score percentiles for reference: p1 0.478, p5 0.809, p25 0.869, p50 0.906,
p90 0.933.

A worked example of the low tier earning its keep — `s03_perspective_000000`, a
motion-destroyed frame from the moment the camera was picked up, containing no
clearly visible board:

```json
{"score": 0.662, "tier": "low",
 "bbox": [184, 430, 235, 480], "area": 1649, "rectangularity": 0.673,
 "corner_confidence": [0.497, 0.072, 0.783, 0.638],
 "corner_completion": "affine", "contrast": 15.2}
```

OpenCV fired on a patch of patterned floor in the bottom-left corner. Three
signals independently say so: the score (0.662, below both cut-offs), the tiny
area, and — the most direct one — a **per-corner confidence of 0.072**, with the
fitter having had to *reconstruct* that corner because no edge could be fitted
there. It is one of the 44 low-tier frames, and it is in **neither** training
variant. This is what the confidence machinery is for.

Tiering is applied **from the sidecars at dataset-build time**, not at labelling
time, so the policy can be revisited without re-running the detector:

```bash
python main.py bootstrap-labels --retier                      # new thresholds, no re-detection
python main.py build-dataset --include-pseudo --pseudo-tiers high --no-manual
python main.py build-dataset --include-pseudo --pseudo-tiers high mid --no-manual
```

Verified negatives are **never** filtered by a confidence tier: they are ground
truth about absence, not pseudo-labels.

---

## 5. The split, and why it is not automatic

Session-grouped, never random — consecutive frames at 24 fps are near-identical
and a random split is self-deception. But *which* session goes where is set
explicitly in `configs/default.yaml`, not by the greedy size-based packer:

```yaml
dataset:
  split_assignment:
    train: [s01_pos, s03_perspective, s04_light, s05_distractor, s07_negative]
    val:   [s02_rotate]
    test:  [s06_hard, s07_negative_held_out]
```

The sessions are **not interchangeable samples** — each is a different
*condition*. Letting frame counts decide which conditions the model never sees
would make the result an accident: the size heuristic wanted to put the negative
session and `s03_perspective` in val/test, which would have meant training a
model with **no negative supervision at all** and then reporting its
false-positive rate.

The negative session is the only source of verified target-free frames, so it has
to be in train (or the network never learns not to fire) *and* in test (or the
false-positive rate is measured on memorised frames). `dataset.group_ranges`
splits it by frame index: **000–030 held out**, 054–145 in train, the two blocks
separated in the recording by the contaminated stretch 031–053. This is weaker
than two independent recordings and is reported as such — the tables below print
the held-out false-positive rate separately and label it.

Resulting datasets:

| variant | train | val | test |
|---|---:|---:|---:|
| `high` tier only | 516 | 174 | 97 |
| `high` + `mid` | 712 | 185 | 114 |

---

## 6. Two-stage training

`main.py train-two-stage`. The labels are noisy *and* biased, so unfreezing
everything at a high learning rate from COCO weights pushes that noise straight
into the pretrained features — the one thing a 700-frame dataset cannot rebuild.

**Stage 1 — "learn to look for it with the features you already have".**
`freeze=10` freezes modules 0–9, which is exactly the backbone (module 9 is the
SPPF, 10–21 the PAN neck, 22 `Detect`). This is **read off the loaded model at
runtime**, not hard-coded — a "frozen backbone" that is not the backbone is
invisible in the loss curve. Only neck + head train, at `lr0=0.01`: they are
effectively re-initialised for a new single-class problem and need to move a long
way. Ultralytics additionally holds frozen BatchNorm layers in eval mode, so their
running statistics survive too.

*Why not `freeze=22` ("only the head")?* That leaves ~1 % of parameters trainable,
and the neck is where multi-scale fusion happens. This object's scale
distribution (1–30 % of the frame) looks nothing like COCO's, and the neck is
precisely the part that must adapt. One config line away if you want it.

**Stage 2 — "now adapt the features themselves".** Everything unfrozen,
`lr0=0.001` (10× lower), starting from stage 1's best. The head is sane by now,
so gradients reaching the backbone are signal rather than noise, and the small LR
bounds how far the representation can drift.

Teacher is **YOLOv8-x** on the GPU, batch 8, AMP. Epoch budget is a measured
wall-clock decision: 94 s/epoch for the first epoch, ~20 s/epoch steady-state in
stage 1 and ~40 s/epoch in stage 2 on the RTX 4060, so 15 + 30 epochs is ~35 min
per run and the confidence ablation needs two runs. `patience` stops earlier when
a run plateaus.

```bash
python main.py train-two-stage --tag high    --data ../dataset/final_high/dataset.yaml
python main.py train-two-stage --tag highmid --data ../dataset/final_highmid/dataset.yaml
```

### mAP against pseudo-labels is not correctness

Stage 1 reaches mAP50 0.99 on the held-out validation session within a few
epochs. That number means **"the model reproduces OpenCV"**, because the
validation labels *are* OpenCV's output — on the frames OpenCV succeeded on. It
says nothing about the 20 % OpenCV missed, and it cannot, by construction. The
only evaluation that answers the actual question is the per-session firing-rate
comparison below, run over **every** frame including the ones that never became
labels.

---

# Round 5 — every frame in, and therefore nothing held out

The user asked for one thing: **train on everything captured, then validate on the
real board.** That is a reasonable call at this stage, and it has one consequence
that has to be stated before any number is quoted.

## Every v3 number in this section is in-sample

All 3408 frames — all 12 scenes, both negative sets — are in v3's training set.
There is **no held-out scene, no held-out negative, no held-out anything**. So:

* v3's per-scene detection rates are **training-set** numbers;
* v3's **false-positive rate is a training-set number too**, and a training-set
  false-positive rate is systematically optimistic — the model has seen those
  exact negatives;
* nothing in this section is evidence of generalisation, and it is labelled
  *(in-sample)* everywhere it appears.

**The honest generalisation evidence is still v2_aug's**, because v2_aug is the
same recipe with less data and it *did* have held-out sets:

| honest, held-out evidence (v2_aug) | value |
|---|---|
| unseen room `d05_otherroom`, never trained on | **100 %** (146/146) |
| false positives on 123 held-out negatives, conf 0.35 | 4.9 % |
| same, conf 0.70 | 0.8 % |

v3 changes only the data, not the recipe, so its generalisation should be **no
worse** than v2_aug's. That is an argument, not a measurement.

**The only thing that can falsify v3 is the live board.** The user has the
hardware; this round's deliverable is a model plus a command, and the real
verdict comes from running it.

## What went in

| | frames | note |
|---|---:|---|
| positives, teacher-labelled | **1891** | 12 scenes, incl. 14 of the 23 truncated wood-desk frames |
| discarded (teacher found nothing) | 98 | **not** written as empty labels |
| negatives — `s07_negative` clean | 123 | verified target-free |
| negatives — capture-test sessions | 1296 | static desk + a large black object |
| **total considered** | **3408** | every frame in `dataset/raw/images` |

After the confidence tier filter (`high+mid`, the winner in rounds 2–4) the built
set is **1694 positives : 1419 negatives = 54 % : 46 %**. The 197 low-tier
positives were dropped on *label quality*, not on data policy — their labels pass
the geometry gate only ~38 % of the time.

### The negative set is 1296 frames of 13 pictures

This is the one number worth arguing about. Measured by pHash at hamming ≥ 4:

| group | frames | unique | |
|---|---:|---:|---|
| capture-test sessions | 1296 | **13** | **1.0 %** |
| `s07_negative` clean | 123 | 123 | 100 % |
| positives | 1891 | 1743 | 92.2 % |

So "all 1296 negatives" is really **13 distinct pictures repeated ~100× each**,
and they make up ~46 % of the training set. Two consequences to watch for:

* the model can learn *"this particular desk is background"* rather than *"no
  3×3 grid means background"* — the repetition inflates their weight without
  adding information;
* ~46 % of every epoch is spent on 13 images.

Deduplication is therefore **off** for this build (`dataset.dedup=false`), because
the user asked for every frame; with it on, those 1296 collapse to 13 and the
negative share falls to 8 %. One flag either way — the measurement above is what
the decision should be made on.

**They are still the right *kind* of negative.** The teacher currently false-fires
on 7.1 % of them, and on **36.7 % of `smoketest`** — whose frames contain a
monitor showing bright icons on a dark screen, i.e. a dark rectangle with
structured bright content, which is precisely the target's own discriminative
cue. That is a genuinely hard negative and exactly what the user's complaint is
about.

## Round 5 results — v3 detects more and false-alarms much more

`weights/student_v3.pt` (YOLOv8-m, `anti_shortcut` preset, 100 epochs, best 92,
val P 0.992 / R 0.994 / mAP50 0.990 / mAP50-95 0.753).

**Everything in the v3 column is in-sample.** Every scene and both negative sets
are in its training data. The v1/v2/teacher columns are marked for what *they*
held out.

| scene | n | teacher | v1 | v2_aug | **v3** *(in-sample)* |
|---|---:|---:|---:|---:|---:|
| s01_pos | 214 | 100.0 % | 99.5 % | 99.5 % | 99.5 % |
| s02_rotate | 217 | 97.2 % | 97.7 % | 99.1 % | 99.1 % |
| s03_perspective | 219 | 98.2 % | 98.2 % | 99.1 % | 98.6 % |
| s04_light | 220 | 93.6 % | 94.1 % | 95.5 % | **95.9 %** |
| s05_distractor | 219 | 95.0 % | 95.9 % | 95.9 % | 95.9 % |
| s06_hard | 143 | 79.7 % | 88.1 % | 86.7 % | **88.8 %** |
| d01_wood | 145 | 100.0 % | 93.1 % | 100.0 % | 100.0 % |
| d02_white | 148 | 89.9 % | 71.0 % | 94.6 % | **96.0 %** |
| d03_floor | 148 | 94.6 % | 79.0 % | 100.0 % | 100.0 % |
| d04_cloth | 147 | 99.3 % | 91.2 % | 100.0 % | 100.0 % |
| d05_otherroom | 146 | 99.3 % | 82.2 % | **100.0 %** *(held out)* | 100.0 % |
| hard truncated 23 | 23 | 60.9 % | 52.2 % | 73.9 % | **87.0 %** |
| **false positives (123)** | 123 | **0.0 %** | **0.8 %** | 4.9 % *(held out)* | **17.1 %** |

### The headline is the last row, and it is bad

v3 false-alarms on **21 of 123 frames it was trained on as negatives** — 3.5× worse
than v2_aug, which had never seen them. A model failing on its own training
negatives is a training failure, not a generalisation failure, and it is a
regression on the one thing the user cares about most.

### Confidence sweep

| conf | FP /123 **v3 (in-sample)** | FP /123 **v2_aug (held out)** | hard 23, v3 | hard 23, v2_aug | d05, v3 | in-domain, v3 |
|---:|---:|---:|---:|---:|---:|---:|
| 0.35 | **17.1 %** (21) | 4.9 % (6) | 20/23 | 17/23 | 146/146 | 96.8 % |
| 0.50 | 8.1 % (10) | 3.2 % (4) | 18/23 | 13/23 | 146/146 | 96.1 % |
| 0.60 | 7.3 % (9) | 2.4 % (3) | 18/23 | 12/23 | 146/146 | 95.9 % |
| **0.70** | **2.4 %** (3) | **0.8 %** (1) | 16/23 | 10/23 | 143/146 | 95.1 % |

The in-sample-vs-held-out gap in those two FP columns is itself the measurement:
17.1 % vs 4.9 % at the same threshold, on the same 123 frames, for two models
that differ mainly in whether those frames were in training. **v3 is more
over-fitted and simultaneously more trigger-happy.**

`inference.confidence` default is now **0.70** — where both models collapse their
false positives while the unseen-scene rate stays ~98–100 %.

### Why — the most likely cause, and it was predicted

The negative set is **1419 frames containing 13 distinct pictures**. Of the 1108
negatives in train, ~90 % are the capture-test desk repeated; the 123 genuinely
useful `s07_negative` frames are ~10 % of the negative signal. Adding 1296
redundant frames did not add negative information — it **diluted** it, and the
loss is dominated by a scene the model already solved.

Two further contributors, in order of my confidence:

1. **The 23 truncated positives come from inside the negative session.**
   `s07_negative` 031–053 (board on the desk) and 000–030 / 054–145 (same desk,
   no board) are the same scene. Teaching "target present" on 23 frames of a
   scene whose other 123 frames are "target absent" is a hard, adversarial
   distinction, and v3 resolves it toward firing.
2. **Mosaic/mixup/cutmix blend negatives with positives**, which injects
   target-like content into frames whose label says "no target" and weakens the
   negative signal exactly where it is scarcest.

Inspected: `runs/evaluation/v3_fp/s07_negative_000000.jpg` — v3 fires at **0.84**
on a dark textured object lying on an orange sheet in a cluttered floor scene.

**The fix to try next is deduplication, not more data**: with `dataset.dedup=true`
those 1296 collapse to 13 and the useful negatives regain ~10× their weight. That
control arm was **not run** — it is another ~2 h and the main line was the
deliverable.

### Latency (loaded machine, medians, n=200)

| route | fp16 total | 41 ms budget |
|---|---:|---|
| OpenCV only | 109.3 ms | **FAIL** |
| **student v3** | **20.7 ms** | **PASS** (43.1 fps) |

Consistent with rounds 3–4 once ambient CPU load is accounted for; v3 is the same
YOLOv8-m architecture as v2, so the 10–27 ms range still applies.

### Which model to run

| priority | pick |
|---|---|
| **fewest false alarms** | `student_v2_aug.pt --conf 0.70` — 0.8 % FP **measured held out**, d05 100 % |
| most detections, accept more false boxes | `student_v3.pt --conf 0.70` — 2.4 % FP *(in-sample, so optimistic)*, hard 23 → 16/23 |

I would run **v2_aug** until the board says otherwise: its false-positive number
is the only one measured on data it never saw, and it is the better number.
v3's advantage is recall on truncated frames, which is real but partly in-sample.

# Round 4 — what "held out" actually meant, and what it did not

The user reported the model was *"much worse in real scenes"*. That turned out to
be partly true, partly a measurement artefact, and the difference matters — so
this section starts by taking the diagnosis apart before fixing anything.

## The flaw in every earlier "held out" number

Rounds 1–3 split by **capture session** and called it leak-proof. It is not, and
the reason is embarrassing in hindsight: **all seven `s0*` sessions are the same
physical scene** — the same board, on the same orange paper, on the same tiled
floor, in the same room. Session-grouping prevented *consecutive-frame* leakage
and nothing else. "Held out" meant "different frames of one scene".

Five new scenes (734 frames) now exist and make a real test possible:

| | frames | what changed |
|---|---:|---|
| `d01_wood` | 145 | wooden desk, laptop/cables/bottle clutter |
| `d02_white` | 148 | white surface |
| `d03_floor` | 148 | bare floor, no paper |
| `d04_cloth` | 147 | **purple** mat |
| `d05_otherroom` | 146 | different room — and an orange sheet lying nearby as a decoy |

## The colour-shortcut hypothesis is not supported

The proposed explanation was that the network learned "dark blob **on orange
paper**". Measured on all 12 scenes (firing rate, every frame, identical code
path):

| scene | n | CV | teacher (v8-x) | student v1 (v8-m) |
|---|---:|---:|---:|---:|
| d01_wood | 145 | 95.9 % | **100.0 %** | 93.1 % |
| d02_white | 148 | 89.2 % | 89.9 % | 71.0 % |
| d03_floor | 148 | 100.0 % | 94.6 % | 79.0 % |
| **d04_cloth (purple)** | 147 | 72.1 % | **99.3 %** | 91.2 % |
| d05_otherroom | 146 | 100.0 % | 99.3 % | 82.2 % |
| **new scenes** | **734** | 91.4 % | **96.6 %** | **83.2 %** |
| in-domain | 1232 | 80.0 % | 94.8 % | 96.0 % |
| `s07` wood-desk 031–053 | 23 | 21.7 % | 60.9 % | 52.2 % |

**The teacher scores 99.3 % on a purple mat.** A model keyed on orange cannot do
that. Neither can it explain CV — which uses no colour information at all — also
scoring 72–100 % on the same scenes. The shortcut story is out.

## The 23-frame set measures difficulty, not domain

The original evidence was 23 frames of the board on a wooden desk. They are not a
background sample; they are a **hard-case** sample. Measuring the teacher's own
detections:

| set | boxes touching the frame edge | mean box area |
|---|---:|---:|
| `s07` wood-desk (23) | **78.6 %** | **19.0 %** of frame |
| d01_wood | 64.9 % | 15.8 % |
| d02_white | 0.0 % | 4.4 % |
| d03_floor | 2.9 % | 3.8 % |
| d04_cloth | 0.0 % | 2.6 % |
| d05_otherroom | 0.0 % | 3.1 % |
| s01_pos (in-domain) | 18.5 % | 5.2 % |

Four fifths of those targets are **cut off by the image border**, at ~4× the
in-domain size, with motion blur on top. `s07_negative_000045` and `000050` both
have the top row of the grid outside the frame entirely. The "box running off the
top of the image" that looked like a failure is the model extrapolating a
partially visible board — defensible behaviour, and not evidence about
backgrounds. Note also `d01_wood`: 64.9 % border-touching, and the teacher still
scores **100 %** there. Truncation alone is not fatal; truncation *plus* extreme
proximity *plus* blur is.

**Generalising "domain collapse" from 23 frames was wrong, and I am recording it
as wrong rather than quietly re-scoping.**

## What does survive, and is worth fixing

**Student v1 has a real generalisation gap.** 96.0 % in-domain vs **83.2 %** on
the new scenes, and below the teacher on all five of them. The teacher keeps more
of its COCO-pretrained generality; the student only ever saw the teacher's
narrow-scene labels. That is the genuine finding, and it is what round 4 targets
— now with five new scenes to train on rather than augmentation alone.

## Was `hsv_h: 0.0` a mistake anyway?

Yes, independently of the shortcut question. Rounds 1–3 disabled hue jitter with
the rationale *"the target is a rigid black quad, colour jitter is useless"*. That
reasoning is about the **object** and ignores the **background**, which is what a
detector spends most of its capacity on. The `anti_shortcut` preset turns it back
on, and the ablation below measures whether it matters.

Two augmentations that were requested are **no-ops for a bbox-only detect
dataset**, verified in the installed `ultralytics 8.4.116` source rather than
assumed:

* `copy_paste` — `data/augment.py::CopyPaste.__call__` returns immediately when
  `len(labels["instances"].segments) == 0`. Our labels are boxes. (The corner
  quads are in the sidecars, so emitting polygon labels would enable it — a
  concrete future option, not done here.)
* `erasing` — only wired into `classify_transforms()`, never the detect path.
  `cutmix` is the equivalent that does apply, and is used instead.

Greyscale has no Ultralytics knob either, but it does not need one: `RandomHSV`
draws a saturation gain uniformly from `[1-s, 1+s]`, so `hsv_s: 1.0` makes gain 0
— fully desaturated — reachable. That is how the preset gets greyscale frames
without forking anything.

**Verify it actually fired, do not trust the config.** Ultralytics writes
`runs/student/<tag>/train_batch0.jpg` with real augmented samples. In this run's
batch the orange paper appears blue, cyan, magenta, green, yellow and pink across
different tiles, one whole tile is greyscale, and mosaic has composited four
different scenes into single frames. An ablation whose two arms silently share
settings produces a null result that looks like a finding, so this check is
cheap insurance:

```bash
python main.py train-student --tag v2_aug --augment-preset anti_shortcut ...
# then look at runs/student/v2_aug/train_batch0.jpg and runs/student/v2_aug/args.yaml
```

## Round 4 results — multi-scene data closes the gap

The teacher relabelled all 12 scenes (2112 frames). Per-scene yield, which is
also the honest picture of the teacher's own domain bias:

| scene | frames | labelled | missed | yield |
|---|---:|---:|---:|---:|
| d01_wood | 145 | 145 | 0 | 100.0 % |
| d02_white | 148 | 133 | 15 | 89.9 % |
| d03_floor | 148 | 140 | 8 | 94.6 % |
| d04_cloth | 147 | 146 | 1 | 99.3 % |
| d05_otherroom | 146 | 145 | 1 | 99.3 % |
| s01_pos | 214 | 214 | 0 | 100.0 % |
| s02_rotate | 217 | 211 | 6 | 97.2 % |
| s03_perspective | 219 | 215 | 4 | 98.2 % |
| s04_light | 220 | 206 | 14 | 93.6 % |
| s05_distractor | 219 | 208 | 11 | 95.0 % |
| s06_hard | 143 | 114 | 29 | 79.7 % |
| **total** | **2112** | **1877** | **89** | **95.5 %** |

The teacher's bias is mild on backgrounds (89.9–100 % on the new scenes) and
concentrated on *difficulty* (`s06_hard` 79.7 %). Same rules as always: 89
undetected positives **discarded**, 123 verified negatives get empty labels, the
23 contaminated frames skipped — they are now a test set instead.

**Confidence tiering is where the domain bias hides.** The teacher is confident
in-domain and much less so on the new scenes, so a global threshold quietly
deletes the data just collected:

| scene | labels | kept by `high+mid` |
|---|---:|---:|
| s05_distractor | 208 | 98 % |
| s01_pos | 214 | 98 % |
| d01_wood | 145 | 92 % |
| d05_otherroom | 145 | 90 % |
| d04_cloth | 146 | 76 % |
| **d03_floor** | 140 | **50 %** |

Thresholds were re-derived from this run's distribution (p50 0.806 → `high 0.81`,
p10 0.699 → `mid 0.70`) so that no scene drops below half. Reusing round 3's
`0.83/0.75` would have been worse.

### CV ∪ teacher: measured, then rejected

The union was worth testing because the two detectors fail on different frames.
On a 247-frame sample of the new scenes:

| | teacher | CV | union | CV adds |
|---|---:|---:|---:|---:|
| d03_floor | 92.0 % | 100.0 % | 100.0 % | **+8.0** |
| all 5 new scenes | 97.2 % | 91.9 % | 99.2 % | +2.0 |

Real but small — and adopting it would mix two **incompatible confidence scales**
into one tiering system, which is the exact failure this project already
documented for CV vs teacher thresholds. At 97.2 % teacher recall the trade is
not worth it. `--backend union` is implemented and available; it would matter if
teacher recall on a new domain were low.

### The three-tier result

Both v2 arms trained on the same labels, same split, each to its own early stop
(`patience: 30`); v2-aug ran 100 epochs, v2-noaug stopped at 61 (best 31).

| group | n | CV | teacher | student v1 | v2 **no-aug** | v2 **aug** |
|---|---:|---:|---:|---:|---:|---:|
| in-domain (6 sessions) | 1232 | 80.0 % | 94.8 % | 96.0 % | **96.7 %** | 96.5 % |
| new scenes in train (d01–04) | 588 | 89.3 % | 95.9 % | 83.5 % | 95.2 % | **98.6 %** |
| **held-out scene d05** | 146 | 100.0 % | 99.3 % | **82.2 %** | 99.3 % | **100.0 %** |
| **hard 23 (truncated)** | 23 | 21.7 % | 60.9 % | 52.2 % | **30.4 %** | **73.9 %** |
| false positives (123 neg) | 123 | 12.2 % | **0.0 %** | **0.8 %** | 2.4 % | 4.9 % |

Three separable conclusions:

1. **The data did the heavy lifting.** The generalisation gap is gone even
   *without* the new augmentation: v1 scored 82.2 % on the unseen room, v2-no-aug
   scores **99.3 %**. Five new scenes fixed what no augmentation setting was
   going to fix on one scene.
2. **Augmentation still adds, and where it adds is the interesting part.** On
   d05 it is a ceiling effect (100.0 vs 99.3). On the new scenes it is +3.4. On
   the **hard truncated frames it is +43.5 points** (73.9 % vs 30.4 %) — and note
   v2-no-aug is *worse than v1* there (30.4 % vs 52.2 %). Adding more data
   without augmentation made the model more specialised, not less; the
   augmentation is what turned extra data into robustness.
3. **It costs precision.** False positives 0.8 % (v1) → 2.4 % (no-aug) → 4.9 %
   (aug), i.e. 1 → 3 → 6 of 123. The augmented model is more willing to fire, and
   that is exactly what bought the recall. Against the user's original complaint
   ("it still misrecognises things"), this is a **regression versus student v1**,
   and it is the one number in this round that got worse.

**A direct test of the shortcut claim.** `d05_otherroom` frames contain the board
on bare tile *and an orange sheet lying a metre away*. A model keyed on orange
would fire on the sheet. Running the shipped student over that scene:
`50/50 frames produced 4 corners`, the board detected at conf 0.89, and the
orange sheet ignored in every frame
(`runs/evaluation/infer_v2/d05_otherroom_000070.jpg`). Whatever the model is
using, it is not "find the orange thing".

### Which one to ship

| priority | pick | why |
|---|---|---|
| robustness in new places | `student_v2_aug.pt` | 100 % on the unseen room, 73.9 % on hard frames |
| fewest false alarms | `student_t_highmid.pt` (v1) | 0.8 % FP, but 82.2 % on the unseen room |
| balance | `student_v2_aug.pt --conf 0.5` | untested; raising the threshold trades recall back for precision |

The default recommendation is **`student_v2_aug.pt`**: a model that misses the
target in 18 % of a new room is a worse product than one that occasionally draws
a spurious box, and the false-positive count is 6 frames out of 123. But that is
a judgement about the use case, not a measurement, and the raised-threshold
option has **not** been measured.

### Latency, and a caveat about this machine

`bench --n 200 --decode`, medians, two independent samples taken hours apart.
The GPU was idle both times; the **CPU was not** — this machine runs the user's
own background services, and their load varies:

| route | quiet sample | loaded sample | 41 ms budget |
|---|---:|---:|---|
| OpenCV only (CPU) | 29.4 ms | 122.8 ms | PASS / **FAIL** |
| student v2 fp16 (GPU) | **10.1 ms** | 27.4 ms | **PASS / PASS** |

The student cleared the 24.4 fps budget in **every** sample taken, with 1.5–4×
headroom. The OpenCV route clears it only on a quiet machine — it is CPU-bound
and therefore the one that degrades when anything else runs. Full pipeline
(detect → ROI contour → corners → rectify) measured separately at 11.9 ms.

Numbers in this section are not comparable to rounds 1–3 minute-for-minute
because the ambient load differs; the protocol in
[How to measure latency here](#how-to-measure-latency-here-and-a-reconciliation)
says to state the machine state, so it is stated.

### Weights are additive — the older checkpoints were not touched

Round 4 writes **new files only**. Verified by sha256 + size + mtime against a
baseline captured before any training started:

```
highmid_best.pt        136700346  be837e4ce34a8fac  UNCHANGED
high_best.pt           136700346  fb767933ebf824a7  UNCHANGED
student_t_highmid.pt    52017490  13772ae1b5316494  UNCHANGED
student_t_high.pt       52024466  b294eaa7a8dcb8a9  UNCHANGED
```

New this round: `student_v2_aug.pt`, `student_v2_noaug2.pt`,
`student_v2_noaug_ep30.pt`.

This is enforced in code, not just by convention: `training/common.py::
deploy_weights()` **refuses** to replace an existing checkpoint whose contents
differ, so a repeated or defaulted `--tag` raises `FileExistsError` instead of
destroying half an hour of training. `--overwrite-weights` is the explicit
escape hatch. There are four tests covering it.

### What round 4 did not settle

* **The false-positive regression is unexplained.** 0.8 % → 4.9 % tracks the
  augmentation strength, but no experiment isolates *which* augmentation causes
  it. `mixup`/`cutmix` blend two images and are the obvious suspects.
* **`--conf 0.5` on the augmented model is untested**, and it is the cheapest
  thing that might recover the precision.
* **One held-out scene.** d05 is a single room; leave-one-scene-out across all
  five would be far stronger and costs five training runs.
* **The control arm crashed once.** v2-no-aug first died at epoch 38 (host RAM
  exhaustion in a dataloader worker, not VRAM) and was re-run with
  `workers: 2`. The re-run is what is reported; the crashed run's numbers are
  discarded, not averaged in.
* **Still no ground truth.** Every mAP and every "yield" figure is agreement
  with a pseudo-labeller. The 70 frames in `dataset/manual/` remain unlabelled
  and remain the highest-value work available.
* **Nothing ran against the live board** — the hardware was unavailable all
  round.

# Round 3 — the teacher re-labels, and trains the deployed student

Round 2 proved the network beats the detector that taught it. Round 3 is the
point of having a teacher at all: **relabel the pool with the teacher instead of
with OpenCV**, then train the small model that actually ships.

### Why relabel at all

The teacher's advantage is not that it agrees with OpenCV more often — it is that
it finds the frames OpenCV *missed*, and those are not randomly distributed. They
are concentrated exactly where OpenCV is weak.

```bash
python main.py bootstrap-labels --backend yolo --weights ../weights/highmid_best.pt
```

| session | frames | CV labels | CV missed | teacher labels | teacher missed | gain |
|---|---:|---:|---:|---:|---:|---:|
| s01_pos | 214 | 195 | 19 | **214** | 0 | +19 (+10 %) |
| s02_rotate | 217 | 190 | 27 | **211** | 6 | +21 (+11 %) |
| s03_perspective | 219 | 96 | 123 | **215** | 4 | **+119 (+124 %)** |
| s04_light | 220 | 196 | 24 | **206** | 14 | +10 (+5 %) |
| s05_distractor | 219 | 208 | 11 | **208** | 11 | +0 |
| s06_hard | 143 | 101 | 42 | **114** | 29 | +13 (+13 %) |
| **total** | 1378 | **986** | **246** | **1168** | **64** | **+182 (+18 %)** |

Positive yield 80.0 % → **94.8 %**, discarded misses 246 → **64**. The headline
is `s03_perspective`: **96 → 215 labels**, and those 119 new frames are precisely
the strong-perspective ones the classical detector could never see. The sampling
bias described in round 2 is not merely reduced, it is largely removed.

On the 123 verified-negative frames the teacher produced **0 false positives**
(OpenCV: 15). Same anti-false-negative rules as round 2: undetected positives are
**discarded**, empty labels only for verified negatives, contaminated range
skipped.

### The geometry gate had to be turned down, and that is the whole point

OpenCV's strict rule set (`min_rectangularity` and friends) is load-bearing *for
OpenCV* — it is the only thing holding its false positives at 12 %. Applying the
same rules to the teacher's boxes would have been the single worst thing to do
here: **348 of the teacher's 1168 boxes (30 %) fail that gate**, and they fail it
for the same reason `s03_perspective` scored 44 % in the first place — a
perspective trapezoid is not rectangular.

So the teacher path applies **sanity checks only** (box size, box inside the
frame) and lets confidence do the accepting, while still recording every geometry
verdict in the sidecar. `bootstrap.geometry_gate` makes the choice explicit
(`auto` → strict for `cv`, sanity for `yolo`), the run report counts what a
strict gate would have cost, and there is a test asserting the setting actually
reaches the proposer — a config knob that silently does nothing is worse than no
knob. For the record, `detect_in_roi` still produced a usable quad on **all**
1168 teacher boxes, so nothing was lost geometrically by trusting the teacher.

### Confidence tiers had to be re-derived, not inherited

A detector's confidence and a hand-built heuristic score are different quantities
on different scales. Measured on the same 1355 frames:

| | p5 | p10 | p25 | p50 | p75 | p95 |
|---|---:|---:|---:|---:|---:|---:|
| OpenCV score | 0.809 | 0.833 | 0.869 | 0.906 | 0.923 | 0.936 |
| teacher confidence | 0.713 | 0.750 | 0.794 | 0.830 | 0.857 | 0.886 |

Re-using round 2's `0.88 / 0.80` would have put **87 of 1168** frames in "high"
and called the other 93 % suspect. New cut-offs `0.83 / 0.75` (≈ p50 / p10) were
validated the same way — they have to separate label *quality*, not just split
the axis:

| tier | n | strict gate passes | rectangularity | corner confidence |
|---|---:|---:|---:|---:|
| low < 0.75 | 116 | 37.9 % | 0.608 | 0.460 |
| mid 0.75–0.83 | 466 | 60.7 % | 0.814 | 0.672 |
| high ≥ 0.83 | 586 | 84.1 % | 0.898 | 0.963 |

Monotonic in every column, so the signal is real.

**But there is a trap in it, and it is the same trap as before.** Teacher
confidence is systematically lower on the *hard* sessions:

| session | median confidence |
|---|---:|
| s05_distractor | 0.852 |
| s01_pos | 0.848 |
| s04_light | 0.837 |
| s02_rotate | 0.823 |
| s06_hard | 0.796 |
| **s03_perspective** | **0.794** |

So filtering hard on confidence *re-creates the sampling bias the teacher was
trained to remove*. The per-session tier split makes it concrete:

| session | labels | high | mid | low | **share kept by "high only"** |
|---|---:|---:|---:|---:|---:|
| s05_distractor | 208 | 156 | 45 | 7 | **75 %** |
| s01_pos | 214 | 139 | 65 | 10 | **65 %** |
| s04_light | 206 | 123 | 71 | 12 | **60 %** |
| s02_rotate | 211 | 94 | 97 | 20 | 45 % |
| s06_hard | 114 | 29 | 62 | 23 | **25 %** |
| **s03_perspective** | 215 | 45 | 126 | 44 | **21 %** |

Keeping only the high tier throws away 79 % of the perspective frames and 75 %
of the hard frames while keeping three quarters of the easy ones — i.e. it
recovers the exact distribution OpenCV had. It shows up downstream too: the
high-only dataset's held-out test split is **60 frames instead of 120**. This is
why the tier ablation is re-run rather than inherited from round 2.

## Round 3 results — the student beats the teacher

Same metric, same code path, **every frame of every session**. `s06_hard` is the
only fully clean signal: it was never trained on *and* never used for checkpoint
selection by either model. (`s02_rotate` was the teacher's validation set, so its
labels carry a little of the teacher's own selection bias.)

| session | split | CV | teacher (YOLOv8-x) | **student (YOLOv8-m)** | student, high-only |
|---|---|---:|---:|---:|---:|
| s01_pos | train | 91.1 % | 100.0 % | 99.5 % | 100.0 % |
| s02_rotate | val | 87.6 % | 97.2 % | **97.7 %** | 97.7 % |
| s03_perspective | train | 43.8 % | 98.2 % | **98.2 %** | 97.3 % |
| s04_light | train | 89.1 % | 93.6 % | 94.1 % | 95.9 % |
| s05_distractor | train | 95.0 % | 95.0 % | 95.9 % | 95.4 % |
| **s06_hard** | **test** | 70.6 % | 79.7 % | **88.1 %** | 86.0 % |
| **positive total** | | 80.0 % | 94.8 % | **96.0 %** | 95.9 % |
| **held out only** | | 80.8 % | 90.3 % | **93.9 %** | 93.1 % |
| false positives (123) | | 12.2 % | **0.0 %** | 0.8 % | 1.6 % |
| FP held out (31) | | 12.9 % | **0.0 %** | 3.2 % | 6.5 % |

**The 25 M-parameter student out-detects the 68 M-parameter teacher that labelled
it**: 93.9 % vs 90.3 % on held-out sessions, and **88.1 % vs 79.7 % on
`s06_hard`**. That is the noisy-label averaging effect firing a second time —
first CV → teacher, now teacher → student. It was not a given, and it is the
main empirical result of this round.

It is not free. The teacher makes **zero** false positives on all 123 verified
negatives; the student makes **1**. On the 31 held-out negatives that is 0/31 vs
1/31 — a single frame, which is far too small a sample to call a rate. The honest
statement is: *the student trades roughly one false positive for ~4 points of
held-out recall*, and both remain far better than OpenCV's 12.2 %.

The round-2 tier conclusion **replicated**: `high+mid` beat `high`-only again
(93.9 % vs 93.1 % recall, 3.2 % vs 6.5 % false positives) — better on both axes,
with the same explanation as before, now quantified per session in the tier
table above.

### YOLO metrics (test split)

| | images | instances | P | R | mAP50 | mAP50-95 |
|---|---:|---:|---:|---:|---:|---:|
| student high+mid | 120 | 89 | 0.960 | 0.966 | 0.952 | 0.597 |
| student high-only | 60 | 29 | 0.994 | 1.000 | 0.995 | 0.629 |
| student high+mid (val, best epoch) | 185 | – | 0.983 | 0.974 | 0.981 | 0.688 |

Confusion matrix and PR / P / R / F1 curves are in `runs/student/<tag>/`.

> **These numbers flatter the high-only arm for a structural reason, not a real
> one.** Its test split is 60 frames / 29 instances because the confidence filter
> removed 75 % of `s06_hard` — it is being graded on an easier exam. This is
> exactly why the per-session firing-rate table above, which is computed over
> *all* frames for every model, is the metric that decides, and mAP is not.
> More generally: all mAP here measures **agreement with the teacher's
> pseudo-labels**, not correctness.

### End-to-end (test split)

| | detection | corner extraction | rectification | end-to-end |
|---|---:|---:|---:|---:|
| OpenCV | 82.0 % | 100 % | 100 % | 82.0 % |
| **student** | **91.0 %** | **100 %** | **100 %** | **91.0 %** |

Corner extraction and rectification succeed on everything either route detects,
so the whole end-to-end difference is detection.

### Latency — the student is faster than *both* alternatives

`bench --n 200 --decode`, idle GPU, medians, one model per invocation (the
protocol from [How to measure latency here](#how-to-measure-latency-here-and-a-reconciliation)):

| route | jpeg_decode | detect | **total** | 41 ms (24.4 fps) | headroom |
|---|---:|---:|---:|---|---:|
| OpenCV only (CPU) | 0.74 | 28.63 | **29.4** | PASS | 1.4× |
| teacher YOLOv8-x fp16 | 0.80 | 21.90 | **22.7** | PASS | 1.8× |
| **student YOLOv8-m fp16** | 0.77 | **9.37** | **10.1** | **PASS** | **4.0×** |

Full deployed pipeline (detect → ROI contour → corners → rectify) measured
separately at **11.9 ms, 80.6 fps sustained**.

**A correction the earlier revisions of this document need.** The OpenCV route is
no longer "2–3 ms, essentially free". The recalibration that made it work on real
footage — three `adaptiveThreshold` levels pooled and NMS'd, plus the edge-fitting
corner stage — costs **28.6 ms**. So on this hardware the CNN is not the expensive
option: **the student is 2.9× faster than the OpenCV baseline and 2.3× faster
than the teacher**, while detecting 96.0 % vs 80.0 %. The "you pay latency for
accuracy" trade-off that framed rounds 1–2 no longer exists in either direction.

### Deploy the student. Distillation is not worth doing.

**Deploy the student** (`weights/student_t_highmid.pt`). It is not a compromise
that trades accuracy for speed — on held-out data it is **better than the teacher
at detection** (93.9 % vs 90.3 %; 88.1 % vs 79.7 % on `s06_hard`) *and* **2.3×
faster** (10.1 ms vs 22.7 ms). The only column where the teacher wins is false
positives, by exactly one frame out of 123.

Keep the teacher for what it is good at: **labelling**. It is an offline tool and
its 22.7 ms never has to be paid at runtime.

**Distillation (`distill --mode soft-label`) is not worth running here, and the
reason is that the premise has failed.** Distillation exists to recover accuracy
a smaller student lost to its teacher. The measured gap is:

| | teacher | student | gap |
|---|---:|---:|---:|
| held-out detection | 90.3 % | **93.9 %** | **student +3.6** |
| s06_hard | 79.7 % | **88.1 %** | **student +8.4** |
| false positives (123) | **0.0 %** | 0.8 % | teacher +0.8 |

There is no accuracy deficit to recover — the student is already ahead on the
metric that matters. Soft-label distillation is in any case *the same thing this
round already did* (the teacher relabelled the pool and the student trained on
that), so running it would repeat the experiment rather than add to it. Feature/
logit KD would be a genuine fork of the Ultralytics loss for a student that is
not behind. **Spend the effort on hand labels instead** — see
[what is still unverified](#what-is-still-not-established-after-round-3).

### Why single-stage, after round 2 said two-stage hurt

Round 2 measured that stage 2 *hurt* (fitness 0.801 → 0.700). But it did not show
that full fine-tuning is bad — it showed that **restarting the LR schedule at
~2e-3 while simultaneously unfreezing the backbone** is bad. Those are different
claims, and the round-2 diagnosis pointed straight at the discontinuity.

So the student uses **one continuous cosine schedule, everything trainable, from
COCO weights** — the standard recipe, and the one configuration with no
discontinuity by construction. It reached its best epoch at 15 of 100 and
early-stopped at 45 (`patience: 30`), 19.5 min on the RTX 4060.

Mechanically repeating a falsified recipe would have been the error; so would
concluding "full fine-tuning is bad" from an experiment that never tested it.
`train-student --freeze 10` is wired up so the frozen-backbone variant can be
measured on the student too — that comparison has **not** been run and is listed
as unverified below rather than assumed either way.

### What is still not established after round 3

* **Box placement has been spot-checked, not measured.** A reviewer inspected 24
  `s03_perspective` frames image-by-image and the boxes sat on the board
  (conf 0.78/0.81) including under heavy motion blur and near-side-on views; 22
  of 24 yielded four corners. That closes the *gross* failure mode. It is still
  not a quantitative localisation result, because there is no ground truth to
  measure against — every mAP number here is agreement with pseudo-labels.
  **The 70 sampled frames in `dataset/manual/` remain the single highest-value
  piece of work left.**
* **The false-positive comparison is 1 frame wide.** Student 1/123 vs teacher
  0/123. Directionally the models are ~15× better than OpenCV; between the two
  models this sample cannot distinguish anything. One more negative recording
  would settle it.
* **`s02_rotate` is not a fully clean held-out session** for the student: it was
  the teacher's validation set, so the labels it is scored against inherit a
  little of the teacher's selection. `s06_hard` is the clean one.
* **One seed per arm.** The student-beats-teacher gap (+3.6 held-out, +8.4 on
  s06_hard) is large and consistent across sessions, but it is one run.
* **Frozen-backbone student not tried** (`--freeze 10`).
* **Nothing has run against the live board this round.** The target hardware was
  unavailable, so every number here is offline. The stream path itself was
  verified end-to-end in round 2 via loopback replay.

## Did the network beat the detector that taught it?

**Yes — clearly, and on held-out sessions.** This was the open question of the
whole round and it was not safe to assume: the network's only supervision was an
80 %-recall classical detector, and label noise can just as easily be memorised
as averaged out.

Same metric for both, same code path, **every frame of every session** (nothing
subsetted, `--limit` not used):

```bash
python main.py session-report --backend cv
python main.py session-report --backend yolo --weights ../weights/high_best.pt \
       --compare cv=../runs/evaluation/sr_cv.json
```

| session | split | CV baseline | high (686 lbl) | **high+mid (942 lbl)** |
|---|---|---:|---:|---:|
| s01_pos | train | 91.1 % | 100.0 % | **100.0 %** |
| s02_rotate | **val** | 87.6 % | 98.6 % | **97.2 %** |
| s03_perspective | train | 43.8 % | 99.5 % | **98.2 %** |
| s04_light | train | 89.1 % | 95.9 % | **93.6 %** |
| s05_distractor | train | 95.0 % | 95.4 % | **95.0 %** |
| s06_hard | **test** | 70.6 % | 87.4 % | **79.7 %** |
| **positive total** | | 80.0 % | 96.7 % | **94.8 %** |
| **held out only** (s02+s06) | | 80.8 % | 94.2 % | **90.3 %** |
| false positives, all 123 negatives | | 12.2 % | 1.6 % | **0.0 %** |
| false positives, 31 **held-out** negatives | | 12.9 % | 6.5 % (2/31) | **0.0 %** (0/31) |

Both models beat the baseline on every session. Which of the two to ship is
decided by [the confidence ablation](#the-confidence-ablation-the-mid-tier-bought-real-precision-not-just-caution)
below; the delivered default is **high+mid**.

### The two numbers that actually matter

**1. `s03_perspective`: 43.8 % → 98.2 %.** The hole is filled. Read the caveat
first though: this session is in **train**, and the model only ever saw the *96
easy frames out of 219* that OpenCV managed to label — by construction the mild
end of the perspective range. It now fires on 215 of 219, i.e. it generalised
well past its own labels *within* the session. That is the noisy-label averaging
effect working as hoped, but it is in-sample and cannot carry the conclusion
alone. The out-of-sample version of the same claim is `s06_hard`: **70.6 % →
79.7 % on a session never trained on** (87.4 % for the `high` model), which is
the honest evidence that the network is not merely replaying the teacher.

**2. False positives: 12.9 % → 0.0 % on held-out negatives.** This is the user's actual complaint
("it still misrecognises things sometimes"), and it is the answer to it.
Be careful with the sub-numbers:

* the delivered model's 0.0 % is over all 123 verified-negative frames — but 92
  of those were in the training set, so part of it is memorisation;
* the honest figure is the 31 **held-out** negatives: **12.9 % → 0.0 %**, i.e.
  4 false positives became 0. The direction is unambiguous and it is corroborated
  by the in-sample number, but 0-of-31 is far too small a sample to claim a
  precise rate — "no false positives observed on 31 unseen negative frames" is
  the strongest defensible phrasing, not "0 % false positive rate".
* Reporting the small-sample number instead of the flattering one is the point.
  If more confidence is needed here, record a second negative session; that is
  the cheapest remaining experiment in the whole project.

### The confidence ablation: the mid tier bought real precision, not just caution

Two datasets, identical schedule: `high` only (686 labels) vs `high + mid`
(942 labels). Plus a confidence sweep on the `high` model, so the two can be
compared at *matched operating points* rather than at one arbitrary threshold —
without that sweep, "more conservative" and "better" are indistinguishable.

> **Both arms are compared at stage 1**, which is the like-for-like comparison
> and also the better model in both cases (see the next section). The `high+mid`
> stage 2 was **aborted**, not completed: two `train-two-stage --tag highmid`
> processes were accidentally live at once, VRAM hit 7864/8188 MiB, and Windows
> WDDM spilled into shared memory — throughput fell from ~0.5 s/iter to **8.0
> s/iter, a 16× slowdown**, exactly the failure mode this README warns about
> under [Training on 8 GB](#training-on-8-gb). Since stage 2 had already been
> shown to *hurt* on the `high` arm, it was stopped rather than left to burn
> ~4 hours. `runs/teacher/highmid_stage2/` is that partial run and should not be
> read as a result.

| model | conf | all positives | **held out** | s06_hard | s03_persp | FP all | **FP held out** |
|---|---:|---:|---:|---:|---:|---:|---:|
| CV baseline | – | 80.0 % | 80.8 % | 70.6 % | 43.8 % | 12.2 % | 12.9 % (4/31) |
| high | 0.35 | 96.7 % | **94.2 %** | 87.4 % | 99.5 % | 1.6 % | 6.5 % (2/31) |
| high | 0.50 | 95.8 % | 93.6 % | 86.7 % | 99.1 % | 1.6 % | 6.5 % (2/31) |
| high | 0.65 | 94.7 % | 91.9 % | 83.9 % | 98.6 % | 0.8 % | 3.2 % (1/31) |
| high | 0.80 | 83.7 % | 75.3 % | 52.4 % | 79.5 % | 0.0 % | **0.0 %** (0/31) |
| **high + mid** | 0.35 | 94.8 % | **90.3 %** | 79.7 % | 98.2 % | 0.0 % | **0.0 %** (0/31) |

Read the last two rows together — that is the whole result. Both reach zero false
positives on the held-out negatives, but:

* the `high` model gets there **only by raising its threshold to 0.80**, and its
  held-out recall collapses to **75.3 %** — *below the 80.8 % of the OpenCV
  baseline it was supposed to beat*;
* the `high + mid` model gets there at its default threshold with **90.3 %**.

So the 256 extra mid-tier labels did **not** merely make the model more cautious
— a threshold change can do that, and it costs 15 points of recall. They moved
the **precision/recall frontier itself**. Noisier labels helping is the
counter-intuitive outcome, and it is exactly the label-noise-averaging effect
this round set out to test; it is worth stating that the opposite result was the
more likely prior.

**The round-2 winner is `high + mid` stage 1** (`weights/highmid_best.pt`). It is
the **teacher**: too big to deploy, but it is what relabels the pool in
[round 3](#round-3-the-teacher-re-labels-and-trains-the-deployed-student), and
the deployed model is the YOLOv8-m student trained on its output. Against the
detector that taught it, on data it never saw, it is better on *both* axes at
once:

| | CV baseline | delivered model | |
|---|---:|---:|---|
| held-out recall | 80.8 % | **90.3 %** | +9.5 |
| held-out false positives | 12.9 % | **0.0 %** | −12.9 |

Pick `weights/high_best.pt` instead if recall matters more than the occasional
false alarm (94.2 % / 6.5 %), or run it at `--conf 0.65` for a middle point
(91.9 % / 3.2 %). All three are strictly better than the baseline.

### The two-stage ablation: stage 2 made it worse

| model | val mAP50 | val mAP50-95 | fitness | positives (held out) | FP (held out) |
|---|---:|---:|---:|---:|---:|
| **stage 1** (frozen backbone) | 0.995 | **0.780** | **0.801** | **94.2 %** | **6.5 %** |
| stage 2 (full fine-tune) | 0.991 | 0.668 | 0.700 | 91.9 % | 9.7 % |

Stage 2 lost on **every** measure — validation fitness, held-out recall, and
false positives. Two causes, both visible in `results.csv`:

* the learning-rate step (stage 1 ends at ~1.2e-4, stage 2 restarts at ~2e-3
  *while* unfreezing the backbone) collapses the model to mAP50 0.000 for three
  epochs before it recovers;
* it never regains the localisation quality — mAP50-95 plateaus around 0.5–0.6
  against stage 1's 0.78.

So the honest statement is: **the "feature extraction" stage did the work; the
fine-tuning stage, as scheduled, subtracted from it.** With 516 training images
of a single rigid object that is not surprising — there is not enough data to
justify moving 68 M backbone parameters, and the COCO features were already
sufficient. `train-two-stage` therefore now **deploys the better stage rather
than the last one**, and says so in the log when they differ. The fix to try
next is `stage2.lr0: 0.0002` (see `configs/default.yaml`), not "run stage 2 for
longer".

### What is *not* established

* **mAP here means agreement with OpenCV, not correctness.** The validation
  labels are pseudo-labels. Every mAP number in this section is "how well does
  it reproduce the teacher on the frames the teacher got right". The
  session-report firing rates above are the metric that escapes this, because
  they are computed over *all* frames including the 246 the teacher missed.
* **Box quality is unverified.** The firing rate says a box was drawn, not that
  it is in the right place. With no hand labels there is nothing to check
  against. A detector that fires on the slipper every frame would score 100 %.
  The 70 sampled frames in `dataset/manual/` are exactly what would close this,
  and labelling them is the highest-value next step.
* **One seed, one architecture.** No repeat runs, so the stage-1-vs-stage-2 gap
  is a single observation (though a large and internally consistent one).
* **The held-out negative sample is 31 frames.** 0 false positives out of 31 is
  a good sign, not a rate. One more negative recording would settle it.
* **`s07_negative`'s two blocks are not independent recordings**, just disjoint
  index ranges of one. The held-out false-positive number is better than an
  in-sample one and weaker than a truly independent session.
* **No `highmid` stage 2**, for the reason given above — so "stage 2 hurts" is
  established on one arm, not two.
* **The live-stream numbers came from a loopback replay**, not the board:
  udp:8005 was occupied by the user's OpenCV preview for the whole session (see
  [Two processes cannot share udp:8005](#two-processes-cannot-share-udp8005)).
  The replay re-encodes real captured frames and sends one datagram per JPEG, so
  the socket → decode → detect → corners → rectify path is genuinely exercised;
  what is *not* verified is the board's own timing jitter and packet loss.

---

## TL;DR — the measured conclusion

Hardware: **RTX 4060 Laptop** (Ada, sm_89, 8188 MiB), driver 576.57, CUDA 12.9
capable; torch 2.13.0+**cu126**, ultralytics 8.4.116, installed **inside
`tools/.venv`**.

All figures are **medians** over 200 frames after warm-up. Medians, not means:
this is a thermally managed laptop GPU and the mean is dragged around by
clock-drop outliers (see [Measurement caveats](#measurement-caveats)).

| route | ms/frame | fps | 66.7 ms (15 fps) | 41.0 ms (24.4 fps) |
|---|---:|---:|---|---|
| **A. OpenCV only** (CPU) | **2.0–3.0** | **330–500** | **PASS** | **PASS** |
| **B. YOLOv8-x (shipped) + OpenCV, CUDA fp16** | **25.9** | **23.7 sustained** | **PASS** | **PASS** |
| **B. YOLOv8-m + OpenCV, CUDA fp16** | **22.1–25.5** | **39–45** | **PASS** | **PASS** |
| **B. YOLOv8-m + OpenCV, CUDA fp32** | **21.7–26.0** | **38–46** | **PASS** | **PASS** |
| B. YOLOv8-s + OpenCV, CUDA fp16 | 15.3 | 65 | PASS | PASS |
| B. YOLOv8-n + OpenCV, CUDA fp16 | 15.8 | 63 | PASS | PASS |
| B. YOLOv8-m + OpenCV, **CPU** fp32 | 314 | 3.2 | FAIL | FAIL |
| B. YOLOv8-s + OpenCV, **CPU** fp32 | 134 | 7.4 | FAIL | FAIL |
| B. YOLOv8-n + OpenCV, **CPU** fp32 | 155 | 6.4 | FAIL | FAIL |

The GPU row is ~14× faster than the same model on this CPU. The CPU rows were
re-measured **inside `tools/.venv`** (torch 2.13.0+cu126 running on CPU); an
earlier revision quoted 391 / 233 / 115 ms from a different interpreter — see
[Corrections](#corrections). YOLOv8-n being slower than -s on CPU is
repeatable and is a thread-scheduling artefact at these tiny batch sizes, not
a typo.

**The GPU changes the architectural answer.** On CPU no full-rate YOLO
configuration was viable and a frame-skipping hybrid was required. On the
RTX 4060, **YOLOv8-m clears both budgets with ~1.7× headroom**, so:

* the **frame-skip hybrid is no longer needed** and is retired from the
  recommendation (the code remains, as a fallback for CPU-only deployment);
* **YOLOv8-m stays the deployment model** — no need to drop to -s or -n.

Verified end-to-end with a **really trained** YOLOv8-m (3 epochs, GPU):

```
=== test_cv    [device=cpu]                === test_yolo  [device=cuda:0, fp16]
  detection success      : 81.0 %            detection success      : 71.4 %
  corner extraction      : 100.0 %           corner extraction      : 100.0 %
  rectification success  : 100.0 %           rectification success  : 100.0 %
  total                  : 11.06 ms          total                  : 12.51 ms
  sustained              : 33.6 fps          sustained              : 69.3 fps
```

Accuracy of route A on synthetic scenes with **known ground-truth corners**:

```
detection success       86.2 %      corner error   mean 1.05 px, p95 1.64 px
corner extraction      100.0 %      rectified SSIM mean 0.918, min 0.851
rectification success  100.0 %
```

and on 60 **real** captured frames of a cluttered desk containing a large
black computer mouse: **0 false positives**.

Reproduce:

```bash
python main.py bench --n 200 --decode --devices auto --models yolov8m.pt
python main.py evaluate --synthetic --n 80 --backends cv
```

See [“Do you actually need the neural network?”](#do-you-actually-need-the-neural-network) for the full argument.

---

## What the real data changed

The first version of this document recommended shipping the OpenCV baseline
alone, on the strength of 86 % detection on *synthetic* scenes. **That
conclusion did not survive contact with real footage and is withdrawn.**

1378 real frames were captured across 7 sessions of the actual target: a
**black 3×3 grid board with white digits 1–9, on orange paper, on an indoor
floor**, with slippers, feet, cardboard boxes and chair legs in shot.

### The original baseline scored 0.5–13 %

| session | original | now (raw) | now (valid frames) |
|---|---:|---:|---:|
| s01_pos | 0.5 % | **91.1 %** | **92.7 %** |
| s02_rotate | 9.7 % | **87.6 %** | **89.7 %** |
| s03_perspective | 0.9 % | **43.8 %** | **44.3 %** |
| s04_light | 12.7 % | **89.1 %** | **91.4 %** |
| s05_distractor | 11.0 % | **95.0 %** | **95.0 %** |
| s06_hard | 3.5 % | **70.6 %** | **71.1 %** |
| **positive total** | **~6 %** | **80.0 %** | **81.2 %** |
| s07_negative (false positives) | 0.7 % | 12.2 % | 12.9 % |

Reproduce: `python main.py session-report`

### Why the original failed, and what fixed it

Four assumptions from the task brief turned out to be false on real data.

1. **"Global threshold is fine."** It is not. Otsu picks ~126 on a frame whose
   orange backing paper is itself only ~125 grey, so **82 % of the frame is
   classified "dark"** and the target is swallowed. Absolute brightness of the
   board drifts (101 → 113 between two consecutive frames) while its *relative*
   contrast against the paper stays stable at 31–34 grey levels.
   → **Fix:** `binarize.method: adaptive_multi`, pooling candidates from three
   `adaptiveThreshold` window sizes (61/101/151) and NMS-ing them. A large
   window tracks slow illumination; a small one survives specular highlights.
   This single change took s01 from 0.5 % to ~85 %.

2. **"The target is black with very high contrast."** It is not reliably black
   — it **specularly reflects to brown/tan** (compare `s04_light_000038` with
   `000039`, the same board one frame apart).
   → **Fix:** the absolute-blackness rules are relaxed to near pass-through
   (`black_threshold` 90→120, `min_black_ratio` 0.55→0.15, `max_mean_gray`
   110→190) and `min_contrast` (35→8, *relative*) carries the photometric
   decision.

3. **"Roughly rectangular"** was calibrated on synthetic axis-aligned squares.
   Real perspective turns the board into a trapezoid filling only ~0.6–0.7 of
   its `minAreaRect`, and its contour is ragged where it meets shadow.
   → **Fix:** `min_rectangularity` 0.80→0.55, `min_extent` 0.42→0.34,
   `min_solidity` 0.90→0.80. This is what lifted s03_perspective from 15 % to
   44 %.

4. **"A black square"** — it is not. It is a **3×3 grid of white digits on
   black**, and that interior texture is the single most discriminative cue
   available. Dark boxes, shadows and slippers are *flat* inside; the board is
   not.
   → **Fix:** a new `internal_structure()` cue (`bright_frac`,
   `bright_blobs`) applied as a **conjunctive gate**, not a weighted score.
   Measured: folding it into a weighted score lets a tidy dark rectangle
   compensate its way past and false positives on true negatives go from
   **21 % → 72 %**. As a hard gate it holds them at 12 %.
   Disable with `geometry.require_internal_structure: false` for a
   featureless black square.

Ruled out, so nobody retries it: **HSV saturation does not separate the board
from its surroundings** (inside 104.2 / outside 92.3 on one frame; 100.6 / 99.5
on the next). Segmenting the **orange paper** as a region prior also turned out
to add nothing once adaptive thresholding was in place (183 vs 183 detections
on s01) — so the detector does **not** depend on the orange paper.

### The precision/recall curve is real

Loosening the shape rules keeps buying recall, but false positives rise faster:

| `solidity/extent/rect/bright_frac/blobs` | s01 | s03 | s06 | FP on true negatives |
|---|---:|---:|---:|---:|
| 0.90 / 0.42 / 0.62 / 0.05 / 3 | 82 % | 15 % | 62 % | **5 %** |
| **0.80 / 0.34 / 0.55 / 0.05 / 3 (shipped)** | **92 %** | **45 %** | **72 %** | **15 %** |
| 0.78 / 0.32 / 0.52 / 0.04 / 2 | 97 % | 55 % | 86 % | 37 % |
| 0.75 / 0.30 / 0.50 / 0.04 / 2 | 98 % | 65 % | 89 % | 47 % |

The shipped point trades 10 points of false-positive rate for ~30 points of
perspective recall. Move it with `--set geometry.min_rectangularity=0.62` etc.

## Frame quality — getting the denominator right

Detection rate over *every* captured frame is a misleading statistic for
hand-held footage: a share of frames are motion-destroyed or the target is
simply not in shot. Scoring a detector against those measures the
photographer. `bvp/dataset/frame_quality.py` produces the honest denominator
and doubles as the data-cleaning gate.

```bash
python main.py quality                 # blur/exposure/candidate report + percentiles
python main.py session-report          # detection rate, raw AND quality-gated
```

**Blur** is the variance of the Laplacian — the standard no-reference
sharpness measure. Measured over all 1378 real frames:

```
p1=32  p5=45  p10=57  p25=84  p50=128  p75=179  p90=231  p99=374
```

The distribution is **unimodal**, with no clean sharp/blurred split. Otsu on
the log-distribution proposes **110**, but a visual spot check of each band
shows that would be badly wrong:

* a visibly motion-smeared frame full of boxes and chair legs scores **112**;
* a clean, perfectly readable frame of the board on plain floor scores **60**.

**Laplacian variance is confounded by scene clutter, not just focus.** So the
shipped `blur_min: 45` (≈ p5) is deliberately conservative — it removes only
genuinely destroyed frames (~5 %) rather than pretending to rank quality.
The metric also **saturates**: past σ≈5 all scores collapse to ~2 and stop
being ordered at all (there is a test asserting exactly this).

Result: **95.1 % of real frames are usable**, so the honest denominator is
close to the raw one — the "the photos were bad" hypothesis explains only a
small part of the original failure. The algorithm was the problem.

An unsupervised **"does this frame contain the target"** check is also
provided (`has_candidate`), but it is honestly weak: tuned loose enough not to
reject real targets, it fires on 95 %+ of frames including negatives, because
this scene is full of dark quadrilaterals. It is reported but **not** used in
the shipped usable/unusable decision.

### The negative session is contaminated

`s07_negative` is not a clean negative set: **frames 031–053 (≈23 of 146, 16 %)
actually contain the target**, photographed on a wooden desk. The original
report's "0.7 % false positives" was partly counting *correct* detections.
`session-report --contaminated s07_negative=31-53` excludes them from the
false-positive statistic and counts them separately.

## Corrections

Round 3 added two more, round 2 four. Same rule: recorded so the numbers can be
trusted.

8. **"OpenCV is the cheap option; the CNN costs latency."** No longer true, and
   the earlier tables in this document said otherwise. Making the baseline work
   on real footage (three pooled `adaptiveThreshold` levels + the edge-fitting
   corner stage) took it from ~2-3 ms to **28.6 ms**. Measured on an idle GPU,
   n=200: OpenCV **29.4 ms**, teacher **22.7 ms**, student **10.1 ms**. The
   deployed CNN is now the *fastest* of the three as well as the most accurate.
9. **`validate` was writing its plots into `tools/runs/detect/val*`.** Ultralytics
   defaults `project` to the CWD, so a second runs tree appeared inside the
   package directory where nothing else would ever look for it. Now pinned to
   `runs/evaluation/val_<weights>_<split>/`.

4. **"Better corners will lift the detection rate."** They do not. Edge fitting
   cut mean corner error from 2.92 px to 0.81 px on synthetic ground truth and
   changed the real-footage detection rate by **exactly zero** in all seven
   sessions. Accept/reject is decided by contour metrics before corner
   extraction runs. Two different bugs; only one of them was a corner bug.
5. **The 70 frames in `dataset/manual/` were sampled, not labelled.** `sample`
   pre-creates an empty `.txt` per selected frame, so importing that set would
   have declared 70 target-containing frames to be negatives — silently, and in
   the training set. `build-dataset` now refuses; see
   [the trap](#the-trap-this-caught-on-the-way-through).
6. **The automatic train/val/test packer was the wrong tool here.** Greedy
   size-based bin packing wanted to put the negative session *and*
   `s03_perspective` into val/test, i.e. train a model with no negative
   supervision and then report its false-positive rate. The assignment is now
   explicit in the config; see [section 5](#5-the-split-and-why-it-is-not-automatic).
7. **Stage 2 of the two-stage schedule shocks the model.** Stage 1 ends on its
   cosine floor (~1.2e-4); stage 2 restarts at ~2e-3 *and* unfreezes the
   backbone in the same step. mAP50 goes 0.995 → 0.000 for three epochs before
   recovering. It is recorded in `configs/default.yaml` with the fix (lower
   `stage2.lr0`, or lengthen `stage2.warmup_epochs`) rather than quietly
   smoothed over.

### Earlier corrections

Three things in earlier revisions of this document were wrong. All are fixed
above; recording them so the numbers can be trusted.

0. **"The OpenCV baseline is enough — ship it."** Withdrawn. That was based on
   synthetic scenes; on real footage the same code scored ~6 %. See
   [What the real data changed](#what-the-real-data-changed). Even after a
   ~13× improvement it reaches 80 % at a 12 % false-positive rate, which is
   **not** good enough to deploy alone.

1. **The first YOLO latency table was measured in the wrong interpreter.**
   `tools/.venv` had no torch and no ultralytics at the time — the `[train]`
   extra had never been installed. Those CPU figures (391 / 293 / 175 ms) came
   from the **anaconda base** environment (`D:\Software\anaconda3\python.exe`,
   `torch 2.6.0+cpu`, `ultralytics 8.3.78`), which is unrelated to this
   project. The venv is now self-contained with `torch 2.13.0+cu126` and
   `ultralytics 8.4.116`, and every number in this README comes from it. The
   CPU rows are retained as a labelled CPU-only comparison; anaconda base was
   never modified. Re-measuring the CPU rows in the correct venv also changed
   them materially (YOLOv8-m: 391 → 314 ms), which is exactly why the mistake
   mattered.
2. **The 8 GB batch-size guidance was a guess, not a measurement.** It claimed
   YOLOv8-x OOMs at batch 8. It does not — batch 8 trains fine. Replaced with
   the measured table in [Training on 8 GB](#training-on-8-gb).
3. **The CPU-era recommendation to use the frame-skip hybrid is withdrawn.**
   It was correct when no full-rate YOLO configuration fit the budget. On GPU
   YOLOv8-m fits with ~1.7× headroom, so the hybrid is now only relevant for
   CPU-only deployment. The code remains in `bvp/inference/bench.py`.

## Resolution — correcting the original assumption

The task brief assumed **640×320**. The board says otherwise. The UVC frame
list printed by `src/usb_camera/usb_camera.c:99-105` is:

```
UVC: frame list size = 5, current = 2
  frame[0] = 1280x720
  frame[1] = 800x480
  frame[2] = 640x480   <-- current, actually in use
  frame[3] = 480x320
  frame[4] = 480x854
```

**The stream is 640×480 (4:3).** Confirmed independently by decoding real
frames off the wire. `configs/default.yaml` therefore defaults to
`image: {width: 640, height: 480}`.

The camera can be switched to any of the five modes, so resolution is fully
configurable and **nothing downstream trusts the config value** — the capture
stage records the true size of every frame into
`dataset/raw/metadata/*.jsonl`, and every later stage reads the real shape
from the file it opens.

```bash
python main.py collect --set image.width=800 --set image.height=480
```

### Aspect ratio, letterbox and `rect=True`

640×480 is exactly 4:3, which is the easy case. Ultralytics takes one scalar
`imgsz` and letterboxes to a square by default: 640×480 → 640×640 with 80 px
of grey padding top and bottom. That is **not** a distortion (aspect ratio is
preserved) — it just spends ~25 % of the compute on padding.

`rect=True` makes the dataloader group images by aspect ratio and pad each
batch to the smallest stride-32 multiple that fits, so a homogeneous 4:3 set
trains at 640×480: same geometry, ~25 % less compute, still no stretching.

What we deliberately **do not** do is force a square resize without
letterboxing. Squashing a 4:3 rectangle to 1:1 changes every angle in the
image and destroys the rectangularity prior the entire pipeline depends on.

Caveat, handled in code: Ultralytics cannot combine `rect=True` with mosaic
augmentation (mosaic composes squares). `bvp/training/common.py` detects the
conflict, logs it, and falls back to letterbox training rather than silently
producing a broken dataloader. Set `teacher.augment.mosaic: 0` to keep
`rect=True`.

---

## Install

Requires [uv](https://docs.astral.sh/uv/) and Python ≥ 3.10.

```bash
cd tools
uv venv
uv pip install -e .            # numpy, opencv-python, PyYAML, tqdm  (~80 MB)
```

That is enough for **everything except training a network**: capture, the
OpenCV baseline, geometry filtering, corner extraction, rectification,
pseudo-labelling with `--backend cv`, dataset building, review, active
learning, evaluation and the whole test suite.

### GPU (CUDA) extras

```bash
uv pip install -e ".[train]"          # torch + torchvision (CUDA 12.6) + ultralytics
uv pip install -e ".[sam]"            # + segment-anything
uv pip install -e ".[sam2]"           # + SAM 2
```

> **Use the extra, not the bare package name.** `pyproject.toml` pins
> torch/torchvision to the PyTorch CUDA 12.6 index via `[tool.uv.sources]` +
> `[[tool.uv.index]]`. That binding is only applied when the pyproject is the
> requirement input — `uv pip install torch` with a bare name **silently
> installs the CPU-only wheel from PyPI** and the pin appears to do nothing.
> These all work: `uv pip install -e ".[train]"`,
> `uv pip install ".[train]"`, `uv pip install -r pyproject.toml --extra train`.
> The equivalent escape hatch is
> `uv pip install torch torchvision --index-url https://download.pytorch.org/whl/cu126`.

`uv.lock` is committed and pins the exact resolution
(`torch 2.13.0+cu126` on Linux/Windows, plain `torch 2.13.0` from PyPI on
macOS, since PyTorch publishes no CUDA wheels for macOS). Reproduce it with
`uv sync --extra train`.

Verify the GPU is actually being used:

```bash
python main.py info      # reports torch/CUDA availability and the resolved device
python -c "import torch; print(torch.cuda.is_available(), torch.cuda.get_device_name(0))"
```

Expected on this machine:

```
torch 2.13.0+cu126   cuda available: True   NVIDIA GeForce RTX 4060 Laptop GPU
sm_89   8187 MiB total   ~7099 MiB free
```

### Device selection

Every stage that loads a model takes `device`, defaulting to `auto`
(= `cuda:0` if available, else `mps`, else `cpu`). It is honoured identically
by `train-teacher`, `train-student`, `pseudo-label`, `sam-segment`,
`infer`, `evaluate`, `bench` and `distill`, and the resolved device is always
logged:

```
INFO [bvp.device] device: requested='auto' -> cuda:0 (NVIDIA GeForce RTX 4060 Laptop GPU, 7099 MiB free / 8187 MiB total)
INFO [bvp.infer]  student loaded: best.pt  device=cuda:0 (...)  half=True
```

Override anywhere: `--device cpu` / `--device cuda` / `--device cuda:0` /
`--device 0`, or `--set inference.device=cpu`. Asking for CUDA on a machine
without it warns and falls back to CPU rather than crashing.

### VRAM (8 GB card)

Training memory was **measured**, not guessed — see
[Training on 8 GB](#training-on-8-gb). `amp: true` (mixed precision) is on by
default for CUDA and is what makes the -x teacher fit. `batch: auto` derives a
conservative value from free VRAM at startup.

Every heavy dependency is imported lazily. Without them the pipeline degrades
gracefully instead of crashing:

```
$ python main.py train-teacher
ERROR  optional dependency 'ultralytics' is not installed.
         This stage needs it. Install with:
             cd tools && uv pip install -e .[train]
         (pyproject extra: [train])
```

SAM checkpoint (only for `[sam]`):

```bash
mkdir -p ../weights
curl -L -o ../weights/sam_vit_b_01ec64.pth \
  https://dl.fbaipublicfiles.com/segment_anything/sam_vit_b_01ec64.pth
```

---

## Layout

```
tools/
├── main.py                     single CLI entry point
├── pyproject.toml              light deps + [train]/[sam]/[sam2] extras
├── configs/default.yaml        every threshold in the system
├── tests/                      158 tests, run with only opencv+numpy
└── bvp/
    ├── cli.py                  argparse, all subcommands
    ├── config.py               YAML + dotted access + --set + snapshots
    ├── capture/
    │   ├── udp_receiver.py     UDP:8005 MJPEG → frames + session metadata
    │   └── synthetic.py        ground-truth scene generator (for tests)
    ├── vision/                 no neural networks anywhere in here
    │   ├── contours.py         binarise, contour metrics, photometry
    │   ├── corners.py          extract_four_corners + order_points
    │   ├── rectify.py          getPerspectiveTransform / warpPerspective
    │   └── cv_baseline.py      the complete OpenCV-only detector
    ├── annotation/
    │   ├── sample_initial.py   diversity sampling for the manual set
    │   ├── bootstrap.py       OpenCV or teacher -> YOLO labels + sidecars
    │   ├── pseudo_label.py     teacher → bbox → SAM → geometry → tiers
    │   ├── sam_segment.py      SAM/SAM2, lazy, with OpenCV fallback
    │   ├── geometry_filter.py  the rule engine
    │   ├── review.py           OpenCV GUI + headless fallbacks
    │   └── active_learning.py  hard-sample scoring and selection
    ├── dataset/build_dataset.py  validation + session-grouped split
    ├── training/               train_teacher / train_student / two_stage / distill
    │                             (train-student --tag/--freeze for ablation arms)
    ├── inference/              detector.py (timed) + bench.py
    ├── evaluation/end_to_end.py  success rates, corner error, SSIM
    └── utils/                  paths, YOLO labels, image IO, logging, lazy, quiet
```

Why `tools/` and not `vision/` at the repo root: PlatformIO owns the root, and
`src/`, `lib/`, `include/`, `test/` all have build-system meaning.
`tools/` is the conventional home for host-side tooling and PlatformIO ignores
it entirely. The brief's suggested `vision/` package still exists — as
`bvp/vision/` — so the module names match.

---

## The pipeline

### 0. Create the directory tree

```bash
python main.py init
python main.py info          # paths, counts, which optional deps are present
```

### 1. Collect (`collect`)

```bash
python main.py collect --duration 120
python main.py collect --duration 60 --every 3 --session kitchen_lowlight
```

The wire protocol was **measured, not guessed**:

* One `sendto()` per UVC frame ⇒ **one datagram is one complete JPEG**,
  starting `FF D8`. No custom header, no chunking.
* ~24.7 KB/frame, far over the MTU, carried by IP fragmentation and
  reassembled by the kernel. `recvfrom(65536)` gets the whole thing.
* **Only 26 % of frames end exactly on `FF D9`** — the UVC frame buffer carries
  trailing padding (observed tails `00 00`, `D9 00`, …). Gating on EOI throws
  away three quarters of the stream; the receiver therefore validates SOI and
  then simply tries `imdecode`.
* UDP is best-effort: a lost fragment kills the frame, `imdecode` returns
  `None`, it is counted and skipped, never fatal.

Receive and disk I/O are on **separate threads** behind a bounded queue —
a synchronous `imwrite` in the receive loop stalls `recvfrom` long enough to
overflow the socket buffer. Reported stats:

```
received=400 decoded=400 written=400 dropped(no_soi=0, decode=0, queue=0,
write=0, rate=0) drop_rate=0.00% bytes=9.24MB elapsed=16.4s fps=24.4 qmax=3
```

Each frame gets a metadata record in `dataset/raw/metadata/<session>.jsonl`:
`session_id`, `frame_index`, `recv_time`, `src_addr`, `raw_bytes`,
`width`, `height`. **The session id is what prevents the train/test leak later
on** — record different scenes/lighting as different sessions.

No hardware? Generate ground-truth scenes instead:

```bash
python main.py synth --n 120 --sessions 3 --with-labels
```

### 2. Sample the initial hand-label set (`sample`)

```bash
python main.py sample --n 60
```

**Recommended: 50–80 hand-labelled frames** (30 is the floor, 100 the point of
diminishing returns for a single-class rigid object). The teacher only has to
be good enough to bootstrap pseudo-labels; data *diversity* matters far more
than count.

`random.sample` is actively wrong here. At 24 fps the raw pool is a video —
50 random frames from one 400-frame session are ~50 copies of one image. So:

1. histogram + 4×4 spatial layout + 64-bit DCT pHash per frame
2. near-duplicate removal by pHash Hamming distance (kills consecutive frames)
3. stratification into brightness buckets
4. k-means (or farthest-point) selection inside each bucket
5. a quota for frames where the OpenCV baseline finds *nothing* (candidate
   negatives) and where it finds *several* (clutter)

Aim for coverage of: centre / corners / edges, near and far, rotation 0–90°,
strong perspective, bright and dark, shadows, motion blur, partial occlusion,
partially out of frame, other black objects in shot, and **frames with no
target at all** (an empty `.txt` is a valid, useful negative — `sample`
pre-creates one for every selected frame).

Then label `dataset/manual/images/` into `dataset/manual/labels/` with
labelImg / X-AnyLabeling / Label Studio / CVAT, YOLO txt format.

### 3. Train the teacher (`train-teacher`)

```bash
python main.py train-teacher                                # yolov8x.pt, GPU
python main.py train-teacher --model yolov8l.pt --batch 8
python main.py train-teacher --device cpu                   # force CPU
python main.py train-teacher --set teacher.batch=auto       # derive from free VRAM
```

The teacher is offline-only — it may be big and slow because it is never
deployed. It splits `dataset/manual/` into train/val grouped by session.

#### Training on 8 GB

Verified by **real 1-epoch training runs** on the RTX 4060 Laptop (8188 MiB
total, 6.0–7.1 GB free), imgsz 640, `amp: true`:

| model | batch 4 | batch 8 | batch 16 |
|---|---|---|---|
| YOLOv8-m (student) | OK | OK | **OK** ← default |
| YOLOv8-x (teacher) | OK | **OK** ← default | untested |

> **Windows caveat — you will probably not see a clean OOM.** WDDM lets CUDA
> spill into shared system RAM, so an over-large batch usually does not raise
> `CUDA out of memory`; it just becomes dramatically slower. **Watch the
> per-epoch time**, not only for a crash. (A raw forward+backward probe
> "succeeded" at a 21 GB peak allocation on this 8 GB card — entirely via
> shared memory, and uselessly slow.)

`amp: true` (mixed precision) is the default on CUDA and roughly halves
activation memory; it is what makes the -x teacher comfortable here.
`batch: auto` picks a conservative value from free VRAM at startup and logs it.

### 3b. Bootstrap labels from OpenCV (`bootstrap-labels`)

The shortcut that skips hand labelling entirely for the first round. Full
rationale in [section 3](#3-bootstrapping-labels-without-inventing-negatives).

```bash
python main.py bootstrap-labels                          # defaults match this dataset
python main.py bootstrap-labels --negative s07_negative \
                                --contaminated s07_negative=31-53
python main.py bootstrap-labels --retier                 # new tiers, no re-detection
python main.py bootstrap-labels --preview                # sampled annotated previews
```

Writes `dataset/pseudo/{images,labels,sidecar}`, plus `bootstrap_report.json`
(per-session yield, score percentiles) and `bootstrap_index.json` (one row per
frame: kind, tier, score, bbox source). Frames the detector missed are
**absent**, not empty.

Unlike `pseudo-label`, this stage never needs a network, never calls SAM, and is
the one to use when there is no teacher yet.

### 4. Pseudo-label (`pseudo-label`)

```bash
python main.py pseudo-label --weights ../runs/teacher/weights/best.pt
python main.py pseudo-label --backend cv                    # no network at all
python main.py pseudo-label --device cuda:0 --batch 16      # explicit
python main.py pseudo-label --no-sam --limit 200
```

This is the throughput-bound offline stage (thousands of frames), so it runs
**batched** — one GPU forward pass per `batch` images instead of one per
image. Measured on 150 real 640×480 frames with a trained YOLOv8-m, CUDA fp16:

| `--batch` | throughput | vs batch 1 |
|---:|---:|---:|
| 1 | 7.4 img/s | — |
| 8 | 10.0 img/s | +35 % |
| **16 (default)** | **11.2 img/s** | **+51 %** |
| 32 | 9.7 img/s | +31 % (regresses) |

Batch 32 is slower than 16 — beyond the sweet spot, preprocessing and memory
pressure outweigh the extra parallelism. Minor caveat: accepted-label counts
varied by ±1 % across batch sizes (89–91 of 150), because Ultralytics
letterboxes per batch and fp16 rounding differs slightly; it does not affect
label validity.

Per detection: bbox → SAM (or OpenCV) mask → polygon → 4 corners → the full
geometry rule set → a confidence tier.

| tier | condition | destination |
|---|---|---|
| `accept` | conf ≥ `auto_accept_conf` (0.80) **and** every rule passes | `pseudo/labels` |
| `review` | conf ≥ `review_conf` (0.40), or rules failed | `pseudo/review_queue.json` |
| `reject` | conf < `review_conf` | active-learning pool |

Outputs `pseudo/{images,labels,masks,polygons,preview}` — the preview draws
bbox, mask, polygon, the four labelled corners and the metrics, so a human can
triage a frame in under a second.

### 5. SAM (optional)

Configured under `sam:` in the YAML. `backend: auto` tries SAM2, then SAM,
then falls back to OpenCV, logging exactly why:

```
WARNING no SAM backend available (sam2: sam2 not installed; sam: segment_anything
        not installed) -> falling back to the OpenCV segmenter.
```

The OpenCV fallback thresholds inside the prompt box and keeps the connected
component nearest the box centre. For a high-contrast black object it is
genuinely competitive with SAM — which is itself an argument about how much
machinery this problem needs.

### 6. Review (`review`)

```bash
python main.py review                       # OpenCV GUI
python main.py review --promote-accepted    # bulk-accept the auto-accepted tier
```

Keys: `a`/`space` accept · `d`/`x` reject · `m` needs-manual · `j`/`k` prev/next
· `u` undo · `s` save · `?` help · `q` quit.

State is written to `dataset/reviewed/review_state.json` after **every**
keystroke, so quitting never loses progress and re-running resumes.

Headless machine? The GUI probes highgui first and, if unusable, explains the
alternatives:

```bash
python main.py review --export-contact-sheet sheet.jpg
python main.py review --decide "0,2-5=accept" --decide "6=manual"
```

### 7. Active learning (`select-hard`)

```bash
python main.py select-hard --n 30
```

Ranks every pseudo-labelled frame by a weighted difficulty score: low
confidence, proximity to the accept/review boundary, mask↔box IoU
disagreement, geometry-rule failures, no extractable corners, low
rectangularity, low contrast, multiple detections, and TTA instability. A
diversity penalty stops the batch filling with near-identical frames. Picks
land in `dataset/needs_label/images/` — label those, then retrain.

The loop: **label 30–50 → teacher → pseudo-label → select-hard 20/30/50 →
label → retrain**, until the accept rate plateaus.

### 8. Build the final dataset (`build-dataset`)

```bash
python main.py build-dataset
python main.py build-dataset --include-pseudo     # also un-reviewed labels
```

Sources by priority: `manual/` > `reviewed/` > `pseudo/`. Validates that every
image opens and every label parses (class range, `[0,1]` bounds, positive
size, box inside the image), removes near-duplicates by pHash, and caps
negatives at `max_negative_frac`.

**The split is grouped by capture session, never random.** Consecutive video
frames are nearly identical; a random split puts frame 100 in train and 101 in
test and inflates every metric. With fewer than three sessions the builder
falls back to a contiguous time-block split *and warns loudly* that the test
numbers are weak until you record an independent session. It also errors if a
session ever lands in both train and test.

Writes `dataset/final/dataset.yaml` and `build_report.json`.

### 9. Train the student (`train-student`)

```bash
python main.py train-student
python main.py train-student --tag t_highmid --data ../dataset/final_t_highmid/dataset.yaml
python main.py train-student --freeze 10       # frozen backbone, for comparison
python main.py train-student --set student.epochs=300 --set student.batch=8
```

`--tag` puts the run in `runs/student/<tag>/` and copies its best weights to
`weights/student_<tag>.pt`, so ablation arms coexist. `--freeze` is exposed
because "frozen backbone or full fine-tune" deserves measuring on the student
rather than inheriting the teacher's answer -- it has 3x fewer parameters and
sees more data.

### 9b. Validate (`validate`)

```bash
python main.py validate --weights ../weights/student_t_highmid.pt --split test
```

P / R / mAP50 / mAP50-95 plus the confusion matrix and PR / P / R / F1 curves
Ultralytics writes with `plots=True`. **Read these as agreement with the
labeller, not as correctness** -- the labels are pseudo-labels.

Ultralytics writes P/R/mAP50/mAP50-95, the confusion matrix and the PR curve;
`metrics.json` is dumped alongside.

### 10. Evaluate (`evaluate`)

```bash
python main.py evaluate --backends cv --split test
python main.py evaluate --backends cv yolo --weights ../runs/student/weights/best.pt
python main.py evaluate --synthetic --n 80 --backends cv
```

mAP is not the deliverable — a rectified crop is. So this reports
**Detection Success Rate**, **Corner Extraction Success Rate**,
**Rectification Success Rate**, end-to-end success, and (on synthetic data,
where ground truth exists) per-corner pixel error and rectified SSIM — plus
the full latency table against the fps budget.

### 11. Deploy (`infer`) — and the live comparison

Both backends now print the **same exit summary**, so the two routes can be
compared with numbers instead of impressions:

```bash
# OpenCV (CPU)
cd tools && uv run --no-sync python main.py infer --backend cv --stream --show

# the trained network (GPU, fp16)
cd tools && uv run --no-sync python main.py infer --backend yolo \
    --weights ../weights/high_best.pt --stream --show
```

On exit — **`q`, Esc, `--limit`, Ctrl-C or an exception, all of them** — you get:

```
==============================================================
live stream summary
==============================================================
  backend               : yolo  weights=../weights/high_best.pt
  device / precision    : cuda:0 / fp16
  elapsed               : 6.2 s
  --- stream ---
  datagrams received    : 100
  frames decoded        : 100
  dropped (no SOI)      : 0
  dropped (decode fail) : 0   <- lost UDP fragment; a partial JPEG
  drop rate             : 0.00%
  --- detection (NO ground truth on a live stream) ---
  frames processed      : 100
  frames with >=1 box   : 82
  self-reported firing  : 82.0%   <- NOT recall, NOT precision
  detections per frame  : 0.820
  score p05/median/p95  : 0.647 / 0.804 / 0.851
  --- latency ---
  stage              median     mean      p95   (ms)
  yolo_infer     :    49.62    50.84    60.80
  roi_contour    :    11.61    12.61    18.11
  rectify        :     1.12     1.62     1.90
  ----------------------------------------------------
  total          :    62.36    65.08   budget 66.7 ms @ 15.0 fps -> PASS
  throughput     :    15.0 fps sustained over 100 frame(s)
```

`--save-stats out.json` writes the same thing as JSON, with identical keys for
both backends, so two sessions can be diffed directly.

> **Read "self-reported firing rate" carefully.** A live stream has no ground
> truth, so this is the fraction of frames on which the backend drew a box —
> **not** recall and **not** precision. Pointed at the target it behaves like
> recall; pointed at an empty floor it behaves like a false-positive rate. It is
> only comparable between backends when both watch *the same scene*. Point both
> at the board, then point both at bare floor, and compare the pairs.

`--save-every N` also tags the frames it saves `_hit` / `_miss`, which makes a
post-mortem of the misses a directory listing rather than a hunt.

#### Two processes cannot share udp:8005

Both the receiver and any other preview set `SO_REUSEADDR`, so the second `bind()`
**succeeds** — and then on Windows a *unicast* datagram is delivered to only one
of the sockets. The second process sits there receiving nothing.

Confirmed here: with the OpenCV preview already running, a second `infer
--stream` received 0 datagrams for 8 s. So:

* **close the other preview window before starting the second one.** That is the
  whole fix.
* `--idle-timeout` (default 10 s) now stops the run instead of blocking forever,
  and prints this exact diagnosis rather than a silent hang.
* To run both at once you would need the board to multicast, or a local fan-out
  relay. Neither is worth building for a preview.

`libjpeg` prints `Corrupt JPEG data: premature end of data segment` straight to
file descriptor 2 whenever a UDP fragment is lost — not a Python warning, not a
`cv2.error`, and unaffected by `cv2.setLogLevel`. It is now **diverted and
counted** (`bvp/utils/quiet.py` swaps fd 2 around each `imdecode`), so the output
stays readable and the count is reported instead of the noise.

### 11b. `infer` on a folder

```bash
python main.py infer --backend cv --stream --show          # live off UDP:8005
python main.py infer --backend yolo --weights ../runs/student/weights/best.pt
python main.py infer --backend yolo --weights best.pt --device cuda:0 --precision fp16
python main.py infer --backend yolo --weights best.pt --device cpu    # no GPU
```

Teacher and SAM are **not** in this path. Online it is:

```
UDP → jpeg_decode → [YOLOv8-m] → bbox → ROI → OpenCV threshold/contour
    → 4 corners → getPerspectiveTransform → warpPerspective
```

### 12. Distillation (`distill`) — lowest priority

```bash
python main.py distill --teacher ../runs/teacher/weights/best.pt
```

`soft-label` mode is **implemented**: the teacher relabels the pool, the
student trains on the expanded teacher-scored set — distillation *through the
data*. Feature/logit KD is **not implemented**; `bvp/training/distill.py`
contains the 5-step plan (subclass `DetectionTrainer`, hook matching neck
layers, 1×1 channel adapter, MSE + KL terms). It needs a genuine fork of the
Ultralytics training loop and is explicitly the last priority.

---

## The corner-ordering problem

`order_points()` returns **TL → TR → BR → BL**, clockwise on screen.

The widely copied recipe is wrong:

```python
s = pts.sum(1);  tl = pts[argmin(s)]; br = pts[argmax(s)]
d = diff(pts, 1); tr = pts[argmin(d)]; bl = pts[argmax(d)]
```

For a square rotated ~45° (a diamond) the top and left vertices can share the
same `x+y`, two corners collapse into one slot, and `warpPerspective` silently
produces a mirrored or folded image. Near-square shapes with mild perspective
break it too — exactly this project's target.

Instead:

1. Sort the four points by polar angle around their centroid. In image
   coordinates (y down) **ascending `atan2` walks clockwise on screen**, which
   always yields a valid non-self-intersecting cycle.
2. Rotate that cycle to start at the top-most point (ties broken left-most,
   with a 1 px tolerance so axis-aligned rectangles are stable against
   sub-pixel jitter).

Stated honestly: for rotations ≳45° the "TL" slot holds whatever corner is
physically highest. A rotated square has no distinguishable corners — that
ambiguity is inherent, not a bug. The guarantee is *cyclic clockwise order
plus a deterministic start*, which is exactly what `getPerspectiveTransform`
needs. Evaluation compares rotation-invariantly (`best_cyclic_match`).

`extract_four_corners()` sweeps `approxPolyDP` epsilons for a convex 4-gon and
falls back to `minAreaRect` + `boxPoints` when the mask is blurred, occluded
or noisy.

Verified by `tests/test_corners.py` and `tests/test_rectify.py`: ordering under
all 24 permutations, rotations 0/15/30/45/60/90/120/179°, noisy masks, the
diamond case, and a **round trip** — warp a template with an asymmetric
pattern through a known homography, detect it, rectify it, and assert SSIM
against the original. A 90° ordering error would pass a bbox check but fails
SSIM, which is the point.

---

## Do you actually need the neural network?

The brief asked for a judgement backed by evidence. Here it is.

> **Verdict: yes, you need it.** On real footage the tuned OpenCV baseline
> reaches 80.0 % recall / 12.2 % false positives, and only 44 % under strong
> perspective. The evidence below is kept for the reasoning, but the conclusion
> is settled by [What the real data changed](#what-the-real-data-changed).

**Note: the GPU changed part of this answer.** Latency is no longer an argument
against YOLO — on the RTX 4060 it fits comfortably. What remains is an argument
about *complexity and dependencies*, which is weaker but still real.

**Evidence for "no" (all of it measured on synthetic data — see the caveat above):**

1. **Cost.** 2–3 ms on the CPU: no GPU required, no model to train, no weights
   to ship, no CUDA runtime to install (~3 GB), works on any machine. In the
   head-to-head above the 3-epoch YOLOv8-m scored **71.4 %** detection against
   the baseline's **81.0 %** on the same test split. That gap should close with
   real training — but it has to be *earned*, it is not free.
2. **Accuracy.** On synthetic scenes with known ground truth the OpenCV route
   gets 1.05 px mean corner error and 0.918 rectified SSIM, with 100 % corner
   extraction and 100 % rectification on everything it detects.
3. ~~**Specificity.** Zero false positives on 60 real frames of an empty desk.~~
   **Superseded**: that was an empty-desk capture-test session with no target
   present and near-original thresholds. On the real target sessions the
   recalibrated detector runs at **12.2 %** false positives.
4. The target's priors (black, high contrast, convex, rectangular) are
   *exactly* what a threshold-and-contour pipeline is optimal for. A CNN would
   spend 25 M parameters relearning `cv2.threshold`.

**Evidence for "yes":**

0. **Latency is no longer a blocker.** YOLOv8-m + OpenCV runs at 22–26 ms
   (39–45 fps) on this GPU — inside both budgets with ~1.7× headroom, and
   12.5 ms in the end-to-end evaluation. If a GPU is present in deployment,
   the detector is affordable.
1. **Small-blob confusion.** Shape and colour alone cannot separate the target
   from a 30×30 black speck. `size_prior()` in `cv_baseline.py` mitigates this
   by distrusting blobs near the `min_area` floor, but the real fix is setting
   `geometry.min_area` to about half the smallest expected target — which
   requires knowing your working distance. A detector learns this from data.
2. **Global thresholding is brittle** under strong lighting gradients, glare or
   a genuinely dark background. `binarize.method: auto` (Otsu → adaptive →
   fixed) helps but is not free.
3. **Detection recall was 86.2 %** on randomly parameterised synthetic scenes:
   very small, heavily occluded, or partially-out-of-frame targets are missed.
   That 14 % is where a detector earns its keep.

**Recommendation — updated after the real data arrived.**

The measurement asked for in point 1 below has now been done, and the answer
came back **negative**: the OpenCV baseline reaches **80.0 % recall at a 12.2 %
false-positive rate** on real footage, with `s03_perspective` at only 44 %.
That is not deployable on its own. **Train the YOLO route.**

0. **Go to YOLOv8-m.** The user should label the 60–80 frames. Concretely:
   `python main.py sample --n 70` (now quality-gated, so none of that budget is
   wasted on smeared frames) → hand-label → `python main.py train-teacher` →
   `python main.py pseudo-label` → `review` → `build-dataset` →
   `train-student`. The improved OpenCV detector is still valuable here: at
   80 % recall it is a perfectly good **bootstrap pseudo-labeller**
   (`pseudo-label --backend cv`), so the teacher can be trained without waiting
   for a fully manual set.
1. ~~Measure route A on real footage first.~~ **Done — see above.**
2. **Full-rate YOLOv8-m on GPU is affordable**: it meets the budget with ~1.7×
   headroom, and the training pipeline is built and verified on this GPU.
3. **Do not use the frame-skip hybrid unless deploying CPU-only.** It was
   necessary on CPU; on GPU it buys nothing and costs a stale box.
4. **Keep the OpenCV stage either way.** Even in the YOLO route the corners
   come from `cv2` inside the detected ROI — that is where the sub-pixel
   accuracy comes from, and it costs 2.6 ms.
5. **Prefer detect over segment.** The `-seg` head costs extra compute to
   produce a coarse mask that OpenCV then has to clean up anyway; with a
   high-contrast target, thresholding inside the detected ROI gives a sharper
   boundary than a 160×160 prototype mask. `--segment` on `pseudo-label` still
   writes polygon labels if you want to test the alternative.

### How to measure latency here (and a reconciliation)

Two independent measurements of the *same* teacher weights disagreed by ~10 ms,
which is worth recording rather than averaging away. Both are listed; neither is
retracted.

| who | mode | n frames | `yolo_infer` median | end-to-end | conditions |
|---|---|---:|---:|---:|---|
| this run | `--stream` | 120 | **21.1** | 25.9 | replay at ~24 fps, GPU idle |
| this run | `--src` | 24 | 26.9 | 33.9 | back-to-back, GPU idle |
| this run | `--src` | 123 | 25.5 | 32.0 | back-to-back, GPU idle |
| this run | `--src` | 150 | 24.3 | 30.9 | back-to-back, GPU idle |
| this run | `--src` | 400 | **23.6** | 29.8 | back-to-back, GPU idle |
| this run | `--src` | 150 | 26.6 | 33.3 | **first run, GPU cold** (990 MHz) |
| this run | `--stream` | 120 | **49.6** | 62.4 | **while training** (GPU contended) |
| reviewer | `--src` | 24 | **35.1** | 47.3 | conditions not recorded |
| reviewer | `--src` | 123 | **36.7** | – | conditions not recorded |

Three effects are separable and measured:

1. **Sample size inflates the median at small n.** 24 frames → 26.9 ms, 400
   frames → 23.6 ms, monotonically. `infer --src` warms up on only
   `min(3, len(images))` frames, so cuDNN autotune is still settling through the
   first timed frames. Worth ~3 ms; it does *not* explain a 10 ms gap.
2. **Rate-limited arrival is faster than back-to-back**, by ~4 ms — the GPU gets
   idle gaps and never builds a queue. `--stream` numbers are therefore not
   comparable with `--src` numbers, in either direction.
3. **Concurrent GPU load dominates everything else**: the same command measured
   49.6 ms while a training run held the card, versus 21.1 ms idle. That is
   +28 ms, far larger than the other two effects combined.

The reviewer's 35–37 ms sits between "idle" and "training", which is what a
partially loaded or thermally warm GPU looks like. It was **not reproducible
here** across seven attempts on an idle card, so the residual is attributed to
machine state at their measurement time and left standing as a second data point
rather than discarded.

**Protocol used for every latency number in this document from here on:**

```bash
# GPU otherwise idle (check: nvidia-smi --query-compute-apps=pid --format=csv)
python main.py bench --n 200 --devices auto --models <weights>
```

* **median**, never mean — a laptop GPU's mean is dragged by clock-drop outliers;
* **n ≥ 200** so warm-up does not leak into the statistic;
* one model per invocation (back-to-back models heat the card, previously
  measured to push YOLOv8-m from 22 ms to 47 ms);
* state whether the GPU was otherwise idle, because it is the single biggest term.

### Measurement caveats

* **Medians, not means.** This is a thermally managed laptop GPU. Across three
  back-to-back 200-frame trials of the same config the median was stable
  (YOLOv8-m fp32: 25.5 / 21.7 / 26.0 ms) while the mean moved much more.
  `bench` prints median, mean and p95; PASS/FAIL is decided on the median.
* **Sustained load matters.** Benchmarking m, s and n back-to-back heated the
  GPU enough to push YOLOv8-m's median to 47 ms; a single-model run gives
  22–26 ms. Real deployment will sit between the two.
* **Warm-up is mandatory and excluded.** The first CUDA inference costs ~2.3 s
  (context creation, kernel load, cudnn autotune). `bench`, `evaluate` and
  `infer` warm up before starting the timer, and call
  `torch.cuda.synchronize()` before stopping it — CUDA is asynchronous, so
  timing without it measures queue submission, not work done.
* **`cudnn.benchmark = True`** is set whenever a CUDA device is resolved
  (`bvp/utils/device.py`). Input geometry is fixed at 640×480 so autotune pays
  off; with variable sizes it would not.
* **fp16 vs fp32 is a wash for YOLOv8-m here** (22.1 vs 21.7 ms median): at
  batch 1 this model is launch-latency bound, not compute bound. fp16 helped
  clearly for YOLOv8-s (15.3 vs 36.2 ms). fp16 remains the CUDA default because
  it halves activation memory, which matters on an 8 GB card.
* **Ultralytics 8.4 renamed `half` → `quantize`.** The deprecated `half=True`
  warned on every call *and* measured slower (29.2 vs 28.6 ms);
  `training/common.py::precision_kwargs()` detects the installed spelling.

---

## Configuration

Everything lives in `configs/default.yaml`. Nothing is hard-coded; override
from the CLI without editing files:

```bash
python main.py pseudo-label --set pseudo_label.auto_accept_conf=0.9 \
                            --set geometry.min_rectangularity=0.85
python main.py train-student --config configs/my.yaml --set student.epochs=300
```

A user config is deep-merged over the defaults, so it only needs the keys it
changes. Every run writes a `config_snapshot.yaml` next to its outputs.

Sections: `project` (classes, seed) · `paths` · `image` · `capture` ·
`sampling` · `teacher` · `student` · `pseudo_label` · `sam` · `geometry` ·
`binarize` · `rectification` · `active_learning` · `dataset` · `evaluation` ·
`inference` · `logging`.

### One threshold worth understanding

`geometry.min_extent` is `contour_area / axis_aligned_bounding_rect_area`. For
a square rotated by θ this is exactly `1/(|cos θ| + |sin θ|)²`:

| θ | 0° | 27° | 45° | 63° | 90° |
|---|---|---|---|---|---|
| extent | 1.00 | 0.55 | **0.50** | 0.56 | 1.00 |

An "obviously reasonable" 0.65 silently rejects **every rotated target**. The
default is 0.42 (0.50 rotation floor minus perspective headroom), and
rotation-invariant `min_rectangularity` (minAreaRect based) does the real
shape work. This bug was caught by the test suite, not by inspection.

---

## Reproducibility

* `project.seed` seeds python / numpy / torch, and is passed to Ultralytics
  with `deterministic=True`.
* `config_snapshot.yaml` is written into every run directory.
* Logs go to stderr and to `runs/logs/<command>_<timestamp>.log`.
* Outputs are partitioned: `runs/{capture,teacher,student,pseudo_label,evaluation,review,active_learning,logs}`.
* Dataset provenance: `dataset/final/build_report.json` records source counts,
  drop reasons, group count, and which sessions went into which split.

---

## Tests

```bash
python main.py selftest          # or: python -m pytest tests/ -q
```

**158 passed, 1 skipped, 103 subtests** (the skip is the "missing dependency"
message test, which is only meaningful when torch is *not* installed).

The suite still passes in a venv with **only opencv + numpy** — the GPU-only
assertions skip themselves. Device tests cover `auto`/`cpu`/`cuda`/`cuda:0`/
`0`/`mps` spellings, the torch-vs-ultralytics device string formats, the
out-of-range-index fallback, the fp16 policy (never forced on CPU), the batch
hints, and that `precision_kwargs()` matches the installed Ultralytics.

`test_no_torch_at_import_time` now runs in a **fresh subprocess**: with torch
installed, an in-process check would be meaningless because another test has
already resolved a device. Before torch was installed that test passed
vacuously — this is the version that actually proves lazy loading.

Covered: config load/override/snapshot and code↔YAML default drift; that
importing the package never pulls in torch; the UDP receive path against a
real local socket (including padded and corrupt datagrams, and metadata
schema); corner ordering under permutation, rotation and noise; the diamond
failure mode; rectification round-trips with SSIM; auto output sizing;
YOLO label legality (malformed input rejected, written labels always legal,
polygon labels); session parsing; dataset build, split coverage and leak
prevention; the geometry filter accepting real targets and rejecting bright
regions, circles and specks; SAM's OpenCV fallback; a full `--backend cv`
pseudo-labelling run; active-learning ranking; and diversity sampling on a
video-like pool.

---

## Troubleshooting

**`collect` receives nothing.** The board pushes to a hard-coded IP. Check
`platformio.ini [connection] host` matches this PC's *current* address (DHCP
moves it). The receiver binds `0.0.0.0` and needs no IP of its own. Verify
with `ffplay -f mjpeg -i "udp://0.0.0.0:8005"`.

**High `drop_rate` / `dropped_queue`.** Disk cannot keep up. Use
`--every 2`, `--format raw` (no re-encode), or raise `capture.so_rcvbuf`.

**`no SAM backend available`.** Expected without `[sam]`; it falls back to
OpenCV. Install the extra and download the checkpoint to silence it.

**Review GUI fails.** Use `--export-contact-sheet` + `--decide`, or edit
`review_state.json` directly.

**`rect=True` warning during training.** Mosaic and rect are mutually
exclusive; set `teacher.augment.mosaic: 0` to keep rect.

**`torch.cuda.is_available()` is False.** You almost certainly installed the
CPU wheel. `uv pip install torch` with a bare package name **bypasses**
`[tool.uv.sources]`. Reinstall with `uv pip install -e ".[train]"`, or
`uv pip install torch torchvision --index-url https://download.pytorch.org/whl/cu126`.
Check with `python main.py info`.

**Training got very slow instead of crashing.** On Windows an over-large batch
spills into shared system RAM rather than raising `CUDA out of memory`. Lower
`--batch`, or use `--set student.batch=auto`.

**`'half' is deprecated` warnings.** You are on Ultralytics ≥ 8.4 with older
code; `precision_kwargs()` handles this — make sure you are not calling
`predict(half=...)` directly.
