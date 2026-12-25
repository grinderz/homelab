"""Migrate a disposable legacy session with a stub for Docker inspect."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

COPY = Path(__file__).resolve().parents[1] / "scripts/copy-session.sh"


@unittest.skipUnless(
    sys.platform == "linux" and shutil.which("rsync"), "requires GNU find, mv and rsync"
)
class SessionTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.src = self.root / "old session"
        self.src.mkdir()
        self.link = self.root / "alias"
        self.link.symlink_to(self.src)
        self.state = self.root / "new"
        (self.state / "data").mkdir(parents=True)
        self.dest = self.state / "data/rtorrent/.session"
        docker = self.root / "docker"
        docker.write_text('#!/bin/sh\n[ "$1" = inspect ] && echo exited\n')
        docker.chmod(0o700)
        self.name = "A" * 40 + ".torrent"
        for suffix in ("", ".rtorrent", ".libtorrent_resume"):
            (self.src / (self.name + suffix)).write_text("data")

    def copy(self, source):
        return subprocess.run(
            ["sh", COPY, "legacy", source, self.state],
            cwd=self.root,
            env={"PATH": str(self.root) + os.pathsep + os.environ["PATH"]},
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_orphan_metadata_is_rejected_before_publication(self):
        for suffix in (".rtorrent", ".libtorrent_resume"):
            with self.subTest(suffix=suffix):
                orphan = self.src / ("B" * 40 + ".torrent" + suffix)
                orphan.write_text("data")
                result = self.copy(self.src)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("without its .torrent", result.stderr)
                self.assertFalse(self.dest.exists())
                orphan.unlink()

    def test_directory_alias_is_allowed_but_resume_symlink_is_rejected(self):
        resume = self.src / (self.name + ".libtorrent_resume")
        resume.rename(self.root / "external")
        resume.symlink_to(self.root / "external")
        for source in (self.src, self.link, f"{self.link}/"):
            with self.subTest(source=source):
                result = self.copy(source)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("regular files", result.stderr)
                self.assertFalse(self.dest.exists())
        resume.unlink()
        (self.root / "external").rename(resume)
        result = self.copy(self.link)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.dest / resume.name).read_text(), "data")
        self.assertFalse((self.dest / resume.name).is_symlink())
        self.assertNotEqual(self.copy(self.src).returncode, 0)

    def test_link_introduced_during_transfer_is_never_published(self):
        # Simulate a change before rsync scans the source. Both rsync passes
        # then see the very same link and the checksum comparison succeeds.
        rsync = self.root / "rsync"
        rsync.write_text(
            "#!/bin/sh\nset -eu\n"
            'if [ "$1" = -a ]; then ln -s /dev/null "old session/extra"; fi\n'
            f'exec "{shutil.which("rsync")}" "$@"\n'
        )
        rsync.chmod(0o700)
        result = self.copy(self.link)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("regular files", result.stderr)
        self.assertFalse(self.dest.exists())
