import os
import tempfile
import unittest
from pathlib import Path

from bot import Filesystem


class FilesystemTest(unittest.TestCase):
    def test_filesystem(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "projects"
            root.mkdir()
            project = root / "demo"
            project.mkdir()
            (project / "main.py").write_text('print("hello")\n')
            (project / ".env").write_text("SECRET=value")
            (base / "outside.txt").write_text("private")
            (project / "escape").symlink_to(base / "outside.txt")
            (project / "hidden-link").symlink_to(project / ".env")
            os.mkfifo(project / "pipe")

            state = base / "state.json"
            fs = Filesystem(root, state)
            self.assertEqual(fs.cd("demo"), str(project))
            listing = fs.ls()
            self.assertIn("main.py", listing)
            self.assertNotIn(".env", listing)
            self.assertEqual(fs.cat("main.py")[1], 'print("hello")\n')
            self.assertEqual(Filesystem(root, state).cwd, project)
            for path in ("../../outside.txt", ".env", "escape", "hidden-link", "pipe"):
                with self.subTest(path=path), self.assertRaises((OSError, ValueError)):
                    fs.cat(path)
            self.assertEqual(fs.cd(".."), str(root))
