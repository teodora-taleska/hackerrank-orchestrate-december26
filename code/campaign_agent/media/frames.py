"""Turns creative files into labelled JPEG frames for a vision model.

Images: the file itself (optionally a cropped, enlarged region). Videos: frames at a regular
interval, plus the start and end of every reported engagement segment, plus any timestamps asked
for. Timestamps are measured from the start of the original video, as frame index / fps.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import cv2

VIDEO_EXTS = {".mp4", ".mov", ".webm", ".m4v"}
MAX_FRAMES = 32
MAX_LONG_EDGE = 1568  # keeps each image well inside the vision limits and token budget
MIN_GAP_MS = 250


@dataclass(frozen=True)
class Frame:
    label: str  # "image" or "00:03.0"
    ms: int | None
    jpeg: bytes
    width: int
    height: int


@dataclass(frozen=True)
class MediaInfo:
    file: str
    kind: str  # "image" or "video"
    sha256: str
    width: int
    height: int
    duration_ms: int | None = None
    fps: float | None = None


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fmt_ms(ms: int) -> str:
    return f"{ms // 60000:02d}:{(ms % 60000) / 1000:04.1f}"


def _encode(img, region: tuple[float, float, float, float] | None) -> tuple[bytes, int, int]:
    h, w = img.shape[:2]
    if region:
        x0, y0, x1, y1 = region
        if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
            raise ValueError("region must be fractions with 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1")
        img = img[int(y0 * h): max(int(y1 * h), int(y0 * h) + 1), int(x0 * w): max(int(x1 * w), int(x0 * w) + 1)]
        h, w = img.shape[:2]
        # Enlarge small crops so fine print is legible.
        scale = min(MAX_LONG_EDGE / max(h, w), 4.0)
        if scale > 1:
            img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC)
    h, w = img.shape[:2]
    if max(h, w) > MAX_LONG_EDGE:
        scale = MAX_LONG_EDGE / max(h, w)
        img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
    if not ok:
        raise ValueError("could not encode frame")
    return buf.tobytes(), img.shape[1], img.shape[0]


def is_video(path: Path) -> bool:
    return Path(path).suffix.lower() in VIDEO_EXTS


def image_frames(path: Path, region=None) -> tuple[MediaInfo, list[Frame]]:
    img = cv2.imread(str(path))
    if img is None:
        raise ValueError(f"cannot read image {Path(path).name}")
    info = MediaInfo(Path(path).name, "image", file_sha256(path), img.shape[1], img.shape[0])
    jpeg, w, h = _encode(img, region)
    return info, [Frame("image" if not region else "image (cropped region)", None, jpeg, w, h)]


def plan_timestamps(duration_ms: int, segment_bounds_ms: list[int], requested_ms: list[int]) -> list[int]:
    step = 1000 if duration_ms <= 30000 else 2000
    regular = list(range(0, max(duration_ms - 1, 1), step))
    must = sorted({min(max(t, 0), max(duration_ms - 40, 0)) for t in segment_bounds_ms + requested_ms})
    chosen: list[int] = []
    for t in sorted(must) + regular:  # requested and segment frames first, then fill the grid
        if len(chosen) >= MAX_FRAMES:
            break
        if all(abs(t - c) >= MIN_GAP_MS for c in chosen):
            chosen.append(t)
    return sorted(chosen)


def video_frames(path: Path, segment_bounds_ms: list[int] | None = None, requested_ms: list[int] | None = None,
                 region=None) -> tuple[MediaInfo, list[Frame]]:
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise ValueError(f"cannot open video {Path(path).name}")
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if fps <= 0 or count <= 0:
            raise ValueError(f"video {Path(path).name} reports no frames")
        duration_ms = int(1000 * count / fps)
        info = MediaInfo(Path(path).name, "video", file_sha256(path), width, height, duration_ms, round(fps, 3))
        frames = []
        for ms in plan_timestamps(duration_ms, segment_bounds_ms or [], requested_ms or []):
            index = min(int(round(ms * fps / 1000)), count - 1)
            cap.set(cv2.CAP_PROP_POS_FRAMES, index)
            ok, img = cap.read()
            if not ok or img is None:
                continue
            actual_ms = int(round(1000 * index / fps))
            jpeg, w, h = _encode(img, region)
            frames.append(Frame(fmt_ms(actual_ms), actual_ms, jpeg, w, h))
        return info, frames
    finally:
        cap.release()
