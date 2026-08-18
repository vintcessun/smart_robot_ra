"""bvp - Black-object Vision Pipeline.

Host-side (PC) tooling for the ESP32-S3 UVC camera stream of this repo.

Pipeline
--------
    capture   UDP:8005 MJPEG  ->  dataset/raw
    sample    diversity sampling -> dataset/manual (hand-label these)
    teacher   YOLOv8-x/l trained on the small manual set
    pseudo    teacher (or the pure-OpenCV baseline) labels dataset/raw
    sam       bbox -> mask -> polygon -> 4 corners  (optional, lazy)
    filter    geometry + photometry rules on every pseudo label
    review    OpenCV GUI accept / reject / needs-manual
    select    active learning: hardest N frames for the next labelling round
    build     dedup + validate + session-grouped train/val/test split
    student   YOLOv8-m
    infer     YOLOv8-m -> ROI -> OpenCV corners -> perspective rectification

Only numpy / opencv-python / PyYAML / tqdm are hard dependencies. torch,
ultralytics and SAM are imported lazily and are only needed for the stages
that genuinely require them.
"""

__version__ = "0.1.0"
