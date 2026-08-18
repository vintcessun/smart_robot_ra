"""Dataset / run directory layout.

    dataset/
    |-- raw/            images/      every frame the capture stage saved
    |                   metadata/    one JSONL per capture session
    |-- manual/         images/ labels/            <- 30..100 hand-labelled
    |-- pseudo/         images/ labels/ masks/ polygons/ preview/
    |-- reviewed/       images/ labels/  + review_state.json
    |-- needs_label/    images/          <- active-learning picks
    |-- final/          images/{train,val,test}/  labels/{train,val,test}/
    |                   dataset.yaml
    runs/
    |-- teacher/ student/ pseudo_label/ evaluation/ capture/ review/
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".bmp", ".webp")


@dataclass(frozen=True)
class DatasetPaths:
    root: Path

    # ---------------------------------------------------------------- raw
    @property
    def raw(self) -> Path:
        return self.root / "raw"

    @property
    def raw_images(self) -> Path:
        return self.raw / "images"

    @property
    def raw_metadata(self) -> Path:
        return self.raw / "metadata"

    # ------------------------------------------------------------- manual
    @property
    def manual(self) -> Path:
        return self.root / "manual"

    @property
    def manual_images(self) -> Path:
        return self.manual / "images"

    @property
    def manual_labels(self) -> Path:
        return self.manual / "labels"

    # ------------------------------------------------------------- pseudo
    @property
    def pseudo(self) -> Path:
        return self.root / "pseudo"

    @property
    def pseudo_images(self) -> Path:
        return self.pseudo / "images"

    @property
    def pseudo_labels(self) -> Path:
        return self.pseudo / "labels"

    @property
    def pseudo_masks(self) -> Path:
        return self.pseudo / "masks"

    @property
    def pseudo_polygons(self) -> Path:
        return self.pseudo / "polygons"

    @property
    def pseudo_preview(self) -> Path:
        return self.pseudo / "preview"

    @property
    def pseudo_index(self) -> Path:
        return self.pseudo / "index.json"

    @property
    def review_queue(self) -> Path:
        return self.pseudo / "review_queue.json"

    # ----------------------------------------------------------- reviewed
    @property
    def reviewed(self) -> Path:
        return self.root / "reviewed"

    @property
    def reviewed_images(self) -> Path:
        return self.reviewed / "images"

    @property
    def reviewed_labels(self) -> Path:
        return self.reviewed / "labels"

    @property
    def review_state(self) -> Path:
        return self.reviewed / "review_state.json"

    # -------------------------------------------------------- needs label
    @property
    def needs_label(self) -> Path:
        return self.root / "needs_label"

    @property
    def needs_label_images(self) -> Path:
        return self.needs_label / "images"

    # -------------------------------------------------------------- final
    @property
    def final(self) -> Path:
        return self.root / "final"

    def final_images(self, split: str) -> Path:
        return self.final / "images" / split

    def final_labels(self, split: str) -> Path:
        return self.final / "labels" / split

    @property
    def dataset_yaml(self) -> Path:
        return self.final / "dataset.yaml"

    # ------------------------------------------------------------ actions
    def all_dirs(self) -> list[Path]:
        dirs = [
            self.raw_images,
            self.raw_metadata,
            self.manual_images,
            self.manual_labels,
            self.pseudo_images,
            self.pseudo_labels,
            self.pseudo_masks,
            self.pseudo_polygons,
            self.pseudo_preview,
            self.reviewed_images,
            self.reviewed_labels,
            self.needs_label_images,
        ]
        for split in ("train", "val", "test"):
            dirs += [self.final_images(split), self.final_labels(split)]
        return dirs

    def ensure(self) -> "DatasetPaths":
        for d in self.all_dirs():
            d.mkdir(parents=True, exist_ok=True)
        return self


@dataclass(frozen=True)
class RunPaths:
    root: Path

    def stage(self, name: str) -> Path:
        p = self.root / name
        p.mkdir(parents=True, exist_ok=True)
        return p

    def ensure(self) -> "RunPaths":
        for name in ("capture", "teacher", "student", "pseudo_label", "evaluation", "review", "active_learning"):
            self.stage(name)
        return self


def list_images(directory: str | Path, recursive: bool = False) -> list[Path]:
    directory = Path(directory)
    if not directory.exists():
        return []
    it = directory.rglob("*") if recursive else directory.iterdir()
    return sorted(p for p in it if p.is_file() and p.suffix.lower() in IMAGE_EXTS)


def label_path_for(image: str | Path, labels_dir: str | Path) -> Path:
    return Path(labels_dir) / (Path(image).stem + ".txt")
