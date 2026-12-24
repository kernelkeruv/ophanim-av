"""Display-space edits shared by the video canvas and FFmpeg export."""
from dataclasses import dataclass, replace
from functools import lru_cache
from math import floor
from pathlib import Path


def clamp(value, low, high):
    return min(high, max(low, value))


@dataclass(frozen=True)
class VideoEdits:
    turns: int = 0
    mirrored: bool = False
    zoom: float = 1.0
    center_x: float = 0.5
    center_y: float = 0.5
    brightness: int = 0        # percent of the full RGB range
    contrast: int = 100        # percent about mid-gray
    gamma: int = 100           # display gamma times 100

    def rotate(self, turns):
        x, y = self.center_x, self.center_y
        for _ in range(turns % 4):
            x, y = 1 - y, x
        delta = -turns if self.mirrored else turns
        return replace(self, turns=(self.turns + delta) % 4, center_x=x, center_y=y)

    def flip(self, vertical=False):
        base = self.rotate(2) if vertical else self
        return replace(base, mirrored=not base.mirrored, center_x=1 - base.center_x)

    def viewport(self, zoom, x, y):
        zoom = clamp(zoom, 1.0, 8.0)
        margin = 0.5 / zoom
        return replace(self, zoom=zoom, center_x=clamp(x, margin, 1-margin),
                       center_y=clamp(y, margin, 1-margin))

    def crop(self, width, height):
        w = max(1, floor(width / self.zoom + 0.5))
        h = max(1, floor(height / self.zoom + 0.5))
        x = clamp(floor(width * self.center_x - w/2 + 0.5), 0, width-w)
        y = clamp(floor(height * self.center_y - h/2 + 0.5), 0, height-h)
        return x, y, w, h

    @property
    def tones(self):
        return self.brightness, self.contrast, self.gamma

    def filters(self):
        # Qt displays square pixels and expands the wide or tall axis for anamorphic sources.
        filters = ["scale=w='max(1,round(iw*max(sar,1)))':h='if(gt(sar,0),max(ih,round(ih/sar)),ih)'",
                   "setsar=1"]
        filters += {0: [], 1: ["transpose=clock"], 2: ["hflip", "vflip"],
                   3: ["transpose=cclock"]}[self.turns].copy()
        if self.mirrored:
            filters.append("hflip")
        if self.zoom > 1:
            # Use full-resolution chroma so odd crop origins match the preview.
            filters += ["format=yuv444p", (
                f"crop=w='max(1,round(iw/{self.zoom:.12f}))':h='max(1,round(ih/{self.zoom:.12f}))':"
                f"x='floor(iw*{self.center_x:.12f}-ow/2+0.5)':y='floor(ih*{self.center_y:.12f}-oh/2+0.5)':exact=1"
            )]
        if self.tones != (0, 100, 100):
            formula = (f"round(255*pow(clip((val/255-0.5)*{self.contrast/100}+0.5"
                       f"+({self.brightness/100}),0,1),{100/self.gamma}))")
            filters.extend(["format=gbrp", "lutrgb=" + ":".join(f"{c}='{formula}'" for c in "rgb")])
        filters.extend(["pad=ceil(iw/2)*2:ceil(ih/2)*2:0:0", "format=yuv420p"])
        return ",".join(filters)

    def export_args(self, source: Path, temporary: Path, streams, active_track=-1):
        videos = [s for s in streams if s.get("codec_type") == "video" and
                  not s.get("disposition", {}).get("attached_pic")]
        if not videos:
            raise ValueError("The file contains no video track.")
        default = next((s for s in videos if s.get("disposition", {}).get("default")), videos[0])
        video = videos[active_track] if 0 <= active_track < len(videos) else default
        args = ["-nostdin", "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1",
                "-y", "-protocol_whitelist", "file", "-i", str(source), "-map", f"0:{video['index']}",
                "-map", "0:a?", "-vf", self.filters(), "-c:v", "libx264", "-preset", "fast",
                "-crf", "17", "-fps_mode:v", "passthrough", "-map_metadata", "-1", "-map_chapters", "-1"]
        for i, stream in enumerate(s for s in streams if s.get("codec_type") == "audio"):
            if stream.get("codec_name") in {"aac", "alac", "mp3", "ac3", "eac3"}:
                args += [f"-c:a:{i}", "copy"]
            else:
                args += [f"-c:a:{i}", "aac", f"-b:a:{i}", "256k"]
            args += [f"-map_metadata:s:a:{i}", f"0:s:a:{i}"]
        return args + ["-movflags", "+faststart", "-f", "mp4", str(temporary)]


@lru_cache(maxsize=32)
def tone_table(brightness, contrast, gamma):
    return bytes(floor(0.5 + 255 * clamp((i/255 - 0.5) * contrast/100 + 0.5 + brightness/100,
                                        0, 1) ** (100/gamma)) for i in range(256))
