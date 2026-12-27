"""Drive the upload dialog through a local subprocess. No device tokens or network."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from PySide6.QtCore import QProcess
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from review_lab import LabUpload


class LabUploadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root)))
        self.config = self.root / "ophanim-av" / "lab-device.json"
        self.config.parent.mkdir()
        self.log = self.root / "actions"
        helper = self.root / "helper.py"
        helper.write_text("""
import json, sys
with open(sys.argv[1], 'a') as log:
    print(json.dumps(sys.argv[2:]), file=log)
print(json.dumps({"url": "https://lab.invalid",
                  "cases": [{"id": "a" * 24, "title": "Selected case", "reference": "Review"}]}))
""")
        self.enterContext(patch("review_lab.device_command", return_value=[sys.executable, str(helper), str(self.log)]))
        self.paths = [self.root / "A B.mov", self.root / "image.jpg"]

    def dialog(self):
        view = LabUpload(None, self.paths)
        self.addCleanup(view.close)
        view.show()
        return view

    def wait_idle(self, view):
        for _ in range(200):
            QTest.qWait(10)
            if view.process.state() == QProcess.NotRunning:
                return
        self.fail("Test helper did not exit")

    def test_unpaired_no_contact(self):
        view = self.dialog()
        self.assertIn("pair --url", view.status.text())
        self.assertFalse(view.upload.isEnabled())
        self.assertFalse(self.log.exists())

    def test_must_select_case_and_confirm_files_and_host(self):
        self.config.touch()
        view = self.dialog()
        self.wait_idle(view)
        self.assertIn("https://lab.invalid", view.destination.text())
        self.assertEqual([view.files.item(i).text() for i in range(2)], list(map(str, self.paths)))
        self.assertFalse(view.upload.isEnabled())
        view.cases.setCurrentIndex(0)
        self.assertTrue(view.upload.isEnabled())
        self.assertEqual(self.log.read_text().splitlines(), ['["cases", "--json"]'])
        view.upload.click()
        self.wait_idle(view)
        self.assertEqual(view.uploaded, 2)
        self.assertEqual([json.loads(line) for line in self.log.read_text().splitlines()[1:]],
                         [["upload", "--case", "a" * 24, "--expect-url", "https://lab.invalid", "--", str(path)]
                          for path in self.paths])

    def test_cancel_stops_the_device_process(self):
        self.config.touch()
        with patch("review_lab.device_command", return_value=[sys.executable, "-c", "import time; time.sleep(10)"]):
            view = self.dialog()
        view.reject()
        self.assertEqual(view.process.state(), QProcess.NotRunning)
