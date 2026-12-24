"""Inspect the original file bytes and the first image frame using Fedora OpenCV."""

import argparse
import hashlib
import os
from pathlib import Path
import stat
import sys


def fingerprint(path: Path) -> str:
    import cv2
    import numpy as np
    from PIL import Image

    path = path.expanduser().resolve(strict=True)
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Select a regular image file.")
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        with Image.open(stream) as image:
            width, height = image.size
            if width * height > 40_000_000:
                raise ValueError("Image exceeds the inspection limit of 40 megapixels.")
            gray = np.asarray(image.convert("L"))
        stream.seek(0)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        visual_hash = cv2.img_hash.pHash(gray).tobytes().hex()
        after = path.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_ctime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_ctime_ns
        ):
            raise ValueError("The image changed during inspection.")
    return "\n".join((
        f"Source  {ascii(str(path))}", f"Size  {before.st_size} bytes",
        f"Stored dimensions  {width} × {height} px", f"SHA-256 of file  {digest}",
        f"OpenCV {cv2.__version__} pHash  {visual_hash}",
        "pHash uses the first stored frame converted to grayscale, before EXIF rotation. "
        "Use it to find visually similar images. Use SHA-256 for byte comparisons.",
    ))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    try:
        print(fingerprint(parser.parse_args().image))
    except (ImportError, AttributeError):
        sys.exit("Image fingerprinting requires Fedora python3-opencv, opencv-img_hash and python3-pillow.")
    except Exception as exc:
        sys.exit("Image inspection failed. " + str(exc))
