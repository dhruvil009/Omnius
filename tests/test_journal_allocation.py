from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from omnius.cli import _allocate_journal_dir


class JournalAllocationTests(unittest.TestCase):
    def test_retries_after_concurrent_directory_creation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp)
            started = datetime(2026, 5, 5, 21)
            (journal / "2026-05-05").mkdir()
            original_mkdir = Path.mkdir

            def racing_mkdir(path, *args, **kwargs):
                if path.name == "210000":
                    original_mkdir(path)
                return original_mkdir(path, *args, **kwargs)

            with patch("pathlib.Path.mkdir", new=racing_mkdir):
                selected = _allocate_journal_dir(journal, started)
            self.assertEqual(selected.name, "210000-01")
