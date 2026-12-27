"""Optional demo content. Only use with a separate, non-sensitive data directory."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def configure(store):
    """An isolated sample folder exercises the same read-only rclone path as hosted storage."""
    if not shutil.which("rclone") or os.environ.get("OPHANIM_LAB_REMOTES"):
        return
    directory = store.data / "sample"
    if not (directory / "Intake").is_dir():
        return
    config = store.data / "sample.conf"
    config.write_text(f"[demo]\ntype = alias\nremote = {directory.as_posix()}\n", encoding="utf-8")
    os.environ["RCLONE_CONFIG"] = str(config)
    os.environ["OPHANIM_LAB_REMOTES"] = json.dumps({"Demo storage": "demo:Intake"})


def seed(store):
    """Use prepared stock clips if supplied. Otherwise build a small offline test recording."""
    folder = store.data / "sample"
    names = ("Intersection_01.mp4", "Northbound_02.mp4", "Street_audio.wav", "Crosswalk.jpg",
             "Approach_03.mp4", "Vehicle_still.jpg", "Exterior_audio.wav", "Junction_wide.jpg")
    if (folder / names[0]).is_file():
        case_id = store.create_case("Midtown Intersection", "DEMO-024")
        for name in reversed(names):
            path = folder / name
            if path.is_file():
                with path.open("rb") as stream:
                    item = store.ingest(case_id, name, stream, "Demo footage")
                store.verify(item["id"])
        for at, note in [(3.5, "Wide view of the intersection and all four crosswalks."),
                         (12.8, "Check vehicle positions against the overhead still."),
                         (24.2, "Review the turning lane as the camera moves closer.")]:
            store.add_note(item["id"], note, at)
        return

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "Camera_test.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=duration=12:size=960x540:rate=24", "-c:v", "libx264", "-threads", "2",
                        "-movflags", "+faststart", str(path)], check=True)
        case_id = store.create_case("Camera test", "DEMO-001")
        with path.open("rb") as stream:
            item = store.ingest(case_id, path.name, stream, "Generated test")
        store.verify(item["id"])
        store.add_note(item["id"], "Check frame timing on this generated test pattern.", 2.5)
