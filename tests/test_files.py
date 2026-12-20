import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mrouter.files import write_atomic


class WriteAtomicTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_replaces_the_file(self):
        p = self.dir / "r.json"
        p.write_text("old")
        write_atomic(p, "new")
        self.assertEqual(p.read_text(), "new")
        self.assertEqual(os.listdir(self.dir), ["r.json"])

    def test_a_failed_write_keeps_the_old_file(self):
        p = self.dir / "r.json"
        p.write_text("old")
        with self.assertRaises(UnicodeEncodeError):
            write_atomic(p, "new \udcff")  # can't be encoded: the write stops part-way
        self.assertEqual(p.read_text(), "old")
        self.assertEqual(os.listdir(self.dir), ["r.json"])  # no temporary file left behind

    def test_a_symlink_keeps_pointing_at_its_target(self):
        real = self.dir / "real.json"
        real.write_text("old")
        link = self.dir / "link.json"
        link.symlink_to(real)
        write_atomic(link, "new")
        self.assertTrue(link.is_symlink())
        self.assertEqual(real.read_text(), "new")

    def test_keeps_the_files_permissions(self):
        p = self.dir / "r.json"
        p.write_text("old")
        p.chmod(0o600)
        write_atomic(p, "new")
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)

    def test_the_temporary_file_is_private_and_never_one_that_exists(self):
        p = self.dir / "r.json"
        p.write_text("old")
        p.chmod(0o600)
        mine = self.dir / ("r.json.%d.tmp" % os.getpid())
        mine.write_text("mine")
        seen = []
        real = shutil.copymode

        def copymode(src, dst, **kw):
            seen.append(stat.S_IMODE(os.stat(dst).st_mode))  # the temporary file, before it takes the file's mode
            return real(src, dst, **kw)
        old = os.umask(0o022)
        try:
            with mock.patch("shutil.copymode", copymode):
                write_atomic(p, "new")
        finally:
            os.umask(old)
        self.assertEqual(seen, [0o600])
        self.assertEqual((p.read_text(), mine.read_text()), ("new", "mine"))

    def test_a_new_file_gets_the_usual_permissions(self):
        old = os.umask(0o022)
        try:
            write_atomic(self.dir / "new.md", "text")
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE((self.dir / "new.md").stat().st_mode), 0o644)


if __name__ == "__main__":
    unittest.main()
