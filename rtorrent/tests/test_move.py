"""Exercise the completion hook with real moves inside a temporary tree."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/move-complete.sh"


@unittest.skipUnless(sys.platform == "linux", "the hook requires GNU mv")
class MoveTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Match the container's mount layout without writing outside this tree.
        script = SCRIPT.read_text().replace("/downloads/", "./downloads/")
        script = script.replace('"/$label', '"./$label')
        (self.root / "move").write_text(script)
        self.name = "Two words"
        self.src = self.root / "downloads" / self.name
        self.dest = self.root / "music" / self.name
        self.src.mkdir(parents=True)
        (self.src / "track").write_text("source")
        self.dest.parent.mkdir()

    def move(self, name=None, label="music", path=None):
        return subprocess.run(
            [
                "sh",
                "move",
                path or f"./downloads/{self.name}/",
                label,
                name or self.name,
            ],
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_move_directory(self):
        result = self.move()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.src.exists())
        self.assertEqual((self.dest / "track").read_text(), "source")

    def test_reject_renames_categories_and_untrusted_paths(self):
        for args in (
            {"name": "renamed"},
            {"label": "unknown"},
            {"path": "./downloads/../music", "name": "../music"},
            {"path": f"./downloads/{self.name}/track", "name": f"{self.name}/track"},
            {"path": f"./{self.name}"},
        ):
            with self.subTest(args=args):
                result = self.move(**args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("move skipped", result.stderr)
                self.assertTrue((self.src / "track").exists())
                self.assertFalse(self.dest.exists())

    def test_reject_symlinks(self):
        self.src.rename(self.root / "other")
        self.src.symlink_to(self.root / "other")
        self.assertIn("source is a symlink", self.move().stderr)
        self.src.unlink()
        (self.root / "other").rename(self.src)
        self.dest.parent.rmdir()
        self.dest.parent.symlink_to(self.root)
        self.assertIn("destination unavailable", self.move().stderr)
        self.assertTrue((self.src / "track").exists())

    def test_single_file_collision_keeps_both_files(self):
        (self.src / "track").unlink()
        self.src.rmdir()
        self.src.write_text("source")
        self.dest.write_text("original")
        self.assertNotEqual(self.move().returncode, 0)
        self.assertEqual(self.dest.read_text(), "original")
        self.assertEqual(self.src.read_text(), "source")

    def test_empty_directory_collision_keeps_both_directories(self):
        self.dest.mkdir()
        self.assertNotEqual(self.move().returncode, 0)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertEqual((self.src / "track").read_text(), "source")
