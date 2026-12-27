"""Open local photos and inspect original file bytes and decoded pixels."""

import argparse
from contextlib import contextmanager
from functools import cache
import hashlib
import os
from pathlib import Path
import stat
import sys

HEIF_EXTENSIONS = {".heic", ".heif"}


@cache
def _register_heif():
    try:
        from pillow_heif import register_heif_opener
        register_heif_opener()
    except (ImportError, OSError) as exc:
        raise ValueError("To read HEIC and HEIF photos, install pillow-heif in the OphanimAV "
                         "Python environment or export a JPEG copy from Photos.") from exc


@contextmanager
def open_photo(path, *, stream=None):
    """Use the same primary image for viewing, detection and fingerprinting."""
    from PIL import Image

    if Path(path).suffix.lower() in HEIF_EXTENSIONS:
        _register_heif()
    try:
        with Image.open(stream if stream is not None else path) as photo:
            yield photo
    except (Image.DecompressionBombError, EOFError, SyntaxError, RuntimeError) as exc:
        raise ValueError(f"Could not decode photo: {exc}") from exc


def _phash(gray):
    import cv2
    import numpy as np

    if hasattr(cv2, "img_hash"):
        return cv2.img_hash.pHash(gray).tobytes().hex()
    # The application environment has the HEIF decoder, but standard OpenCV
    # wheels omit contrib. Match img_hash.pHash's DCT sampling and bit order.
    small = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_LINEAR_EXACT)
    block = cv2.dct(small.astype(np.float32))[:8, :8]
    block[0, 0] = 0
    return np.packbits(block > cv2.mean(block)[0], bitorder="little").tobytes().hex()


def fingerprint(path: Path) -> str:
    import cv2
    import numpy as np

    path = path.expanduser().resolve(strict=True)
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Select a regular image file.")
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        with open_photo(path, stream=stream) as image:
            width, height = image.size
            if width * height > 40_000_000:
                raise ValueError("Image exceeds the inspection limit of 40 megapixels.")
            gray = np.asarray(image.convert("L"))
        stream.seek(0)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        visual_hash = _phash(gray)
        after = path.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_ctime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_ctime_ns
        ):
            raise ValueError("The image changed during inspection.")
    return "\n".join((
        f"Source  {ascii(str(path))}", f"Size  {before.st_size} bytes",
        f"Stored dimensions  {width} × {height} px", f"SHA-256 of file  {digest}",
        f"OpenCV {cv2.__version__} pHash  {visual_hash}",
        "pHash uses the primary decoded image converted to grayscale, without additional EXIF rotation. "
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
