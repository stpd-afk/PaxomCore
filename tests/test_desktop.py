import sqlite3
import tempfile
import unittest
from pathlib import Path

from lead_hunter.desktop import import_database


class DesktopImportTests(unittest.TestCase):
    def test_wal_snapshot_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            source, target = path / "исходная база.db", path / "leads.db"
            writer = sqlite3.connect(source)
            try:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("CREATE TABLE leads(id, company_name, phone, source)")
                writer.execute("INSERT INTO leads VALUES (1,'Example',NULL,'browser:yandex')")
                writer.commit()
                import_database(source, target)
                writer.execute("DELETE FROM leads")
                writer.commit()
                with self.assertRaises(ValueError):
                    import_database(source, target)
                copy = sqlite3.connect(target)
                try:
                    self.assertEqual(copy.execute("SELECT company_name FROM leads").fetchone(), ("Example",))
                finally:
                    copy.close()
            finally:
                writer.close()

    def test_unrelated_file_leaves_no_database(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            source, target = path / "invalid.db", path / "leads.db"
            source.write_bytes(b"not a database")
            with self.assertRaises(sqlite3.DatabaseError):
                import_database(source, target)
            self.assertEqual(list(path.iterdir()), [source])
