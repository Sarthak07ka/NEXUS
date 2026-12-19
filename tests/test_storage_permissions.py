"""Tests for newly created SQLite storage permissions."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from nexus.store import NexusStore


class StoragePermissionTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "POSIX mode bits only")
    def test_new_database_and_sidecars_under_permissive_umask(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "newdir" / "nexus.db"
            script = (
                "import json, os, stat, sys; from pathlib import Path; "
                "from nexus.store import NexusStore; os.umask(0); "
                "db = Path(sys.argv[1]); store = NexusStore(db); "
                "store.create_conversation('test'); "
                "paths = [db.parent, db, Path(str(db)+'-wal'), Path(str(db)+'-shm')]; "
                "print(json.dumps([stat.S_IMODE(p.stat().st_mode) for p in paths])); "
                "store.close()"
            )
            result = subprocess.run(
                [sys.executable, "-c", script, str(db)],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(result.stdout), [0o700, 0o600, 0o600, 0o600])

    @unittest.skipUnless(os.name == "posix", "POSIX mode bits only")
    def test_existing_permissions_and_data_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "nexus.db"
            store = NexusStore(db)
            store.create_conversation("persist")
            store.close()
            os.chmod(db, 0o644)
            os.chmod(db.parent, 0o755)
            reopened = NexusStore(db)
            try:
                self.assertEqual(stat.S_IMODE(db.stat().st_mode), 0o644)
                self.assertEqual(stat.S_IMODE(db.parent.stat().st_mode), 0o755)
                self.assertEqual(reopened._conn.execute("SELECT count(*) FROM conversations").fetchone()[0], 1)
            finally:
                reopened.close()

    def test_memory_database_does_not_create_a_file(self):
        with patch("nexus.store.os.open") as open_mock:
            store = NexusStore(":memory:")
            try:
                store.create_conversation("memory")
                open_mock.assert_not_called()
            finally:
                store.close()
