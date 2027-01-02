"""Find faces with YuNet and nothing else: a detector that cannot run must say so.

A weaker stand-in, used in silence, once took a flower print on a shirt for a face, and a video note went out as a
close-up of fabric. Run this file to check the detector in an environment (prepare-workers.sh does).
"""

from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).parent
MODEL = HERE / "face_detection_yunet_2023mar.onnx"
TEST_PICTURE = HERE / "face_test.jpg"
TEST_FACE = (359, 160, 442, 276)  # where the one face in the test picture is
TOLERANCE = 25  # pixels an edge may be out by, as OpenCV versions differ a little
SCORE = 0.7
LONG_SIDE = 640  # larger pictures are shrunk to this first: YuNet misses a face much over 500 pixels wide
BYSTANDER = 0.5  # a face under this fraction of the largest one's width is someone in the background


def faces(image_rgb):
    """The faces in an RGB picture, as (x1, y1, x2, y2) in its pixels."""
    height, width = image_rgb.shape[:2]
    scale = min(1, LONG_SIDE / max(height, width))
    image = cv2.cvtColor(image_rgb, cv2.COLOR_RGB2BGR)
    if scale < 1:
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    detector = cv2.FaceDetectorYN.create(str(MODEL), "", (image.shape[1], image.shape[0]), SCORE)
    _, rows = detector.detect(image)  # each row is x, y, width, height, five landmarks and the score
    if rows is None:
        return []
    return [(x / scale, y / scale, (x + w) / scale, (y + h) / scale) for x, y, w, h in rows[:, :4].tolist()]


def main_faces(boxes):
    """The boxes without the bystanders: a crowd far behind must not stop the crop to the one person in front."""
    widest = max((box[2] - box[0] for box in boxes), default=0)
    return [box for box in boxes if box[2] - box[0] >= BYSTANDER * widest]


def self_check():
    """Raise unless the detector finds the one face in the test picture, where it is."""
    image = cv2.imread(str(TEST_PICTURE))
    if image is None:
        raise RuntimeError("no face test picture")
    found = faces(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
    if len(found) != 1 or max(abs(a - b) for a, b in zip(found[0], TEST_FACE)) > TOLERANCE:
        raise RuntimeError(f"face check failed: {len(found)} faces found, not the one expected")


def spread(total, count):
    """Up to `count` indices spaced evenly through `total` frames."""
    return sorted({(2 * i + 1) * total // (2 * count) for i in range(count)})


def mostly_faceless(frames):
    """Whether most of these sampled frames of a clip have no face, as a garbled one has none."""
    return 2 * sum(bool(faces(np.ascontiguousarray(frame))) for frame in frames) < len(frames)


if __name__ == "__main__":
    self_check()
    print(f"Face check passed (OpenCV {cv2.__version__}).")
