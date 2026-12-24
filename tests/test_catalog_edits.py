import gzip
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from catalog_prune import reconcile
from catalog_schema import init_db, init_review
from ophanim_av import index_one
from review_library import GroupHeading, LibraryModel, load_recordings, sort_recordings
from video_edits import VideoEdits, tone_table


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = init_db(self.root / "catalog.sqlite3")
        self.addCleanup(self.db.close)
        init_review(self.db)
        self.work = self.root / "derivatives"
        self.work.mkdir()
        self.registry = self.root / "intake-sources.json"

    def media(self, path, body=b"data"):
        digest = hashlib.sha256(body).hexdigest()
        with self.db:
            result = self.db.execute("""INSERT INTO media(source_path,sha256,size_bytes,mtime_ns,
                media_type,work_dir,indexed_at,status) VALUES(?,?,?,0,'video',?,'test','complete')""",
                                     (str(path), digest, len(body), str(self.work)))
            row = result.lastrowid
            self.db.execute("INSERT INTO transcript(media_id,start,end,text) VALUES (?,0,1,'previous')", (row,))
            self.db.execute("INSERT INTO review_sources VALUES (?,0)", (str(path),))
        return row, digest

    def reconcile(self, **kwargs):
        return reconcile(self.root, emit=lambda s: None, **kwargs)

    def test_missing_verified_alias_and_legacy_intake(self):
        old, copy, gone, audio = (self.root / p for p in ["a.mov", "b.mov", "c.mp4", "keep.wav"])
        row, digest = self.media(old)
        copy.write_bytes(b"data")
        self.registry.write_text(json.dumps([{"path": str(p), "sha256": d, "size_bytes": 4}
                                              for p, d in ((old, digest), (copy, digest), (gone, ""), (audio, ""))]))
        with self.db:
            self.db.execute("INSERT INTO media_aliases VALUES(?,?,?,?,?)", (str(copy), digest, row, str(old), "test"))
            self.db.execute("INSERT INTO review_labels VALUES(?,?)", (str(old), "Case A"))
        preview = self.reconcile(dry=True)
        self.assertEqual(preview["removed"], 2)
        self.assertEqual(preview["promoted"], 1)
        self.assertEqual(self.db.execute("SELECT source_path FROM media").fetchone()[0], str(old))
        self.assertEqual(self.reconcile(), preview)
        self.assertEqual(self.db.execute("SELECT source_path FROM media WHERE id=?", (row,)).fetchone()[0], str(copy))
        self.assertEqual(self.db.execute("SELECT text FROM transcript WHERE media_id=?", (row,)).fetchone()[0], "previous")
        records, _ = load_recordings(self.db, self.registry)
        self.assertEqual({r.path for r in records}, {str(copy), str(audio)})
        self.assertEqual(next(r for r in records if r.path == str(copy)).labels, ("Case A",))
        self.assertEqual(self.reconcile()["removed"], 0)
        gone.write_bytes(b"back")
        self.assertEqual(self.reconcile()["restored"], 1)
        records, _ = load_recordings(self.db, self.registry)
        self.assertIn(str(gone), {r.path for r in records})

    def test_offline_changed_copy_and_targeted_removal(self):
        old, copy, missing = self.root/"old.mp4", self.root/"copy.mp4", self.root/"gone.webm"
        offline = Path("/run/media") / Path.home().name / "ophanim-unit-unmounted" / "x.mov"
        row, digest = self.media(old)
        self.media(missing, b"other")
        copy.write_bytes(b"edit")
        (self.work/"original-analysis.json").write_text("{}")
        with self.db:
            self.db.execute("INSERT INTO media_aliases VALUES(?,?,?,?,?)", (str(copy), digest, row, str(old), "test"))
            self.db.execute("INSERT INTO review_sources VALUES(?,0)", (str(offline),))
        self.assertEqual(self.reconcile(only=missing)["removed"], 1)
        with gzip.open(next((self.root/"prune-history").glob("*.gz")), "rt") as archive:
            snapshot = [json.loads(line) for line in archive]
        self.assertTrue(any(r.get("transcript", {}).get("text") == "previous" for r in snapshot))
        self.assertEqual(self.reconcile()["deferred"], 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM media").fetchone()[0], 1)
        self.assertTrue((self.work/"original-analysis.json").is_file())

    def test_display_types_numeric_sort_and_group(self):
        paths = [self.root/name for name in ("small.mp4","big.wav","other.png","absent.mov")]
        for p, n in zip(paths[:3], (9, 12000, 100)):
            p.write_bytes(bytes(n))
        with self.db:
            self.db.executemany("INSERT INTO review_sources VALUES (?,0)", [(str(p),) for p in paths])
        rows, _ = load_recordings(self.db, self.registry)
        ordered = sort_recordings(rows, 3, True)
        self.assertEqual([r.size_bytes for r in ordered], [12000,100,9,None])
        model = LibraryModel(None)
        model.show_rows(ordered, "Type")
        self.assertEqual([(h.title,h.count) for h in model.rows if isinstance(h, GroupHeading)],
                         [("Audio",1),("Image",1),("Video",2)])
        self.assertIsNone(model.record_at(0))
        self.assertEqual(model.record_at(1).file_format, "WAV")

    def test_explicit_retry_keeps_previous_and_reruns(self):
        source = self.root/"clip.mp4"
        source.write_bytes(b"data")
        row, _ = self.media(source)
        (self.work/"transcript.txt").write_text("previous")
        probe = {"streams":[{"codec_type":"audio"}], "format":{"duration":"1"}}
        segment = {"start":0.0, "end":1.0, "text":"updated", "words":[]}
        with patch("ophanim_av.ffprobe", return_value=probe), patch("ophanim_av.extract_audio",
                side_effect=lambda p, wav: wav.write_bytes(b"")), patch("ophanim_av.transcribe",
                return_value=([segment], {"duration":1.0})) as speech:
            index_one(self.db, source, self.root, "test", retry_empty=True)
            speech.assert_not_called()
            index_one(self.db, source, self.root, "test", retry=True)
            speech.assert_called_once()
        self.assertEqual(self.db.execute("SELECT text FROM transcript WHERE media_id=?", (row,)).fetchone()[0], "updated")
        prev = next((self.work/"transcript-history").iterdir())
        self.assertEqual((prev/"transcript.txt").read_text(), "previous")
        self.assertIn("previous", (prev/"previous-index.jsonl").read_text())
        self.assertEqual(source.read_bytes(), b"data")


class EditTests(unittest.TestCase):
    def test_transform_composition_and_crop(self):
        initial = VideoEdits().viewport(2, .25, .625)
        self.assertEqual(initial.rotate(1).rotate(3), initial)
        self.assertEqual(initial.flip(True).flip(True), initial)
        self.assertEqual(initial.flip().rotate(1), initial.rotate(-1).flip())
        self.assertEqual(initial.crop(160, 80), (0,30,80,40))
        self.assertEqual(initial.viewport(1, .9, .1), VideoEdits())
        self.assertEqual(tone_table(0,100,100), bytes(range(256)))
        self.assertGreater(tone_table(0,100,175)[64], 64)
        self.assertEqual(tone_table(-100,100,100)[255], 0)
