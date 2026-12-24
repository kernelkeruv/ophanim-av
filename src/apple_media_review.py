"""Read local container and track metadata for the Ophanim media inspector."""

from __future__ import annotations

import argparse
import json
import os
import stat
import struct
import subprocess
import sys
from pathlib import Path


APPLE_TAGS = {
    "com.apple.quicktime.make": "QuickTime make",
    "com.apple.quicktime.model": "QuickTime model",
    "com.apple.quicktime.software": "QuickTime software",
    "com.apple.quicktime.creationdate": "QuickTime creation date",
}
COMMON_TAGS = {
    "creation_time": "Creation time tag",
    **APPLE_TAGS,
}
PROBE_ENTRIES = (
    "format=format_name,duration,start_time,size"
    ":stream=index,codec_type,codec_name,profile,width,height,pix_fmt,"
    "sample_aspect_ratio,display_aspect_ratio,avg_frame_rate,time_base,"
    "start_time,duration,sample_fmt,sample_rate,channels,channel_layout,"
    "bits_per_sample,bits_per_raw_sample"
    ":stream_side_data=rotation:stream_disposition=attached_pic"
    ":format_tags=major_brand,compatible_brands," + ",".join(COMMON_TAGS)
    + ":stream_tags=language," + ",".join(COMMON_TAGS)
)


def _display(value: object) -> str:
    # Keep file-supplied tags on one line and strip terminal and bidi controls.
    return "".join(char if char.isprintable() else " " for char in str(value))[:220]


def _fields(lines: list[str], record: dict, labels: dict, *, indent: str = "") -> None:
    for key, label in labels.items():
        value = record.get(key)
        if value is not None and value not in ("", "N/A", "0/0"):
            lines.append(f"{indent}{label}  {_display(value)}")


def _netatalk_finder_info(data: bytes) -> bytes:
    # Netatalk include/atalk/adouble.h and libatalk/adouble/ad_open.c define
    # the 402-byte EA, its network-order directory and its FinderInfo entry.
    if len(data) != 402 or struct.unpack_from(">II16xH", data) != (0x00051607, 0x00020000, 8):
        return b""
    entries = list(struct.iter_unpack(">III", data[26:122]))
    expected_ids = {4, 8, 9, 14, 0x80444556, 0x80494E4F, 0x8053594E, 0x8053567E}
    if {entry[0] for entry in entries} != expected_ids or (9, 122, 32) not in entries:
        return b""
    previous_end = 122
    for _, offset, length in sorted(entries, key=lambda entry: entry[1]):
        if offset < previous_end or offset + length > len(data):
            return b""
        previous_end = offset + length
    return data[122:154]


def _finder_lines(source: Path) -> list[str]:
    lines = []
    if not hasattr(os, "listxattr"):
        return lines
    try:
        names = os.listxattr(source)
    except OSError:
        return ["FinderInfo attribute listing unavailable on this file."]
    native_names = ("com.apple.FinderInfo", "user.com.apple.FinderInfo")
    for name in (*native_names, "user.org.netatalk.Metadata"):
        if name not in names:
            continue
        try:
            data = os.getxattr(source, name)
        except OSError:
            lines.append(f"Could not read the {name} attribute.")
            continue
        if name not in native_names:
            data = _netatalk_finder_info(data)
        if len(data) != 32:
            lines.append(f"Unrecognized FinderInfo layout in {name}.")
            continue
        lines.append(f"Filesystem attribute  {name}")
        # Apple's FndrFileInfo stores two consecutive four-byte codes.
        for field, code in (("fdType", data[:4]), ("fdCreator", data[4:8])):
            value = f"0x{code.hex()}"
            if all(32 <= byte <= 126 for byte in code):
                value += f" ({code.decode('ascii')!r})"
            lines.append(f"  {field}  {value}")
    return lines


def _track_lines(track: dict) -> list[str]:
    kind = track.get("codec_type", "unknown")
    index = track.get("index", "?")
    heading = f"Stream {_display(index)} · {_display(kind)} · {_display(track.get('codec_name', 'unknown codec'))}"
    if track.get("disposition", {}).get("attached_pic"):
        heading += " (attached picture)"
    lines = [heading]
    _fields(lines, track, {"profile": "Profile", "time_base": "Time base (s/tick)",
                          "start_time": "Start (s)", "duration": "Duration (s)"}, indent="  ")
    if kind == "video":
        if track.get("width") and track.get("height"):
            lines.append(f"  Stored dimensions  {track['width']} × {track['height']} px")
        _fields(lines, track, {"pix_fmt": "Pixel format", "avg_frame_rate": "Average frames/s",
                              "sample_aspect_ratio": "Sample aspect ratio",
                              "display_aspect_ratio": "Display aspect ratio"}, indent="  ")
        for entry in track.get("side_data_list", []):
            _fields(lines, entry, {"rotation": "Display rotation (degrees)"}, indent="  ")
    elif kind == "audio":
        _fields(lines, track, {"sample_rate": "Sample rate (Hz)", "channels": "Channels",
                              "channel_layout": "Channel layout", "sample_fmt": "Decoded sample format"},
                indent="  ")
        for key, label in (("bits_per_sample", "Coded bits per sample"),
                           ("bits_per_raw_sample", "Raw bits per sample")):
            if track.get(key) not in (None, "0", 0):
                _fields(lines, track, {key: label}, indent="  ")
    _fields(lines, track.get("tags", {}), {"language": "Language tag", **COMMON_TAGS}, indent="  ")
    return lines


def inspect_media(path: Path) -> str:
    """Return plain text for a local file. Raise OSError or ValueError on failure."""
    source = Path(path).expanduser().resolve(strict=True)
    before = source.stat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("Select a regular media file.")
    try:
        result = subprocess.run(
            ["ffprobe", "-hide_banner", "-v", "warning", "-protocol_whitelist", "file",
             "-show_entries", PROBE_ENTRIES, "-of", "json", str(source)],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            timeout=30, check=False,
        )
    except FileNotFoundError as exc:
        raise ValueError("Install FFmpeg with ffprobe to inspect local media.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("ffprobe timed out while reading the media headers (30 seconds).") from exc
    if result.returncode:
        raise ValueError(f"ffprobe could not read this file's media headers (exit {result.returncode}).")
    probe = json.loads(result.stdout)
    container = probe.get("format", {})
    tags = container.get("tags", {})
    if not container and not probe.get("streams"):
        raise ValueError("ffprobe found no container or media streams.")

    lines = [f"Source  {_display(source)}"]
    _fields(lines, container, {"format_name": "Container formats reported by ffprobe",
                               "size": "File size (bytes)", "duration": "Duration (s)",
                               "start_time": "Container start (s)"})
    _fields(lines, tags, {"major_brand": "Major brand", "compatible_brands": "Compatible brands",
                          **COMMON_TAGS})
    lines.extend(_finder_lines(source))
    for stream in probe.get("streams", []):
        lines.extend(["", *_track_lines(stream)])

    # ffprobe can include arbitrary tags and URLs in diagnostics. Report the
    # relevant condition without exposing unrelated file content.
    if result.stderr.strip():
        lines.append("")
        if "udta parsing failed" in result.stderr.casefold():
            lines.append("ffprobe reported a UDTA parsing failure. Some user-data tags may be missing.")
        else:
            lines.append("ffprobe emitted a warning while reading the file. Some fields may be incomplete.")
    after = source.stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
    ):
        raise ValueError("The source changed during inspection. Inspect a stable copy.")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("media", type=Path, help="Local movie, audio or image file")
    args = parser.parse_args()
    try:
        print(inspect_media(args.media))
    except (OSError, ValueError) as exc:
        print(_display(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
