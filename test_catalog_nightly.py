"""Catalog initialization and evening schedule without fetching from the Internet."""

from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import catalog_nightly
from test_catalog_fixtures import write_catalog


class CatalogNightlyTest(unittest.TestCase):
    def test_first_boot_and_failed_provider_retry_are_independent_of_evening_refresh(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            output = root / "output"
            output.mkdir()
            fixtures = root / "fixtures"
            write_catalog(fixtures)
            calls = {"tvmaze": 0, "apple-movies": 0}

            def refresh(name, filename):
                calls[name] += 1
                if name == "tvmaze" and calls[name] == 1:
                    raise ValueError("synthetic provider failure")
                (output / filename).write_bytes((fixtures / filename).read_bytes())

            tasks = {
                "tvmaze": lambda: refresh("tvmaze", "tvmaze.json"),
                "apple-movies": lambda: refresh("apple-movies", "apple_movies.json"),
            }
            now = datetime(2030, 6, 2, 10, tzinfo=catalog_nightly.SHANGHAI)
            with patch.object(catalog_nightly.LOGGER, "warning"):
                catalog_nightly.run_due(output, now, tasks)
            self.assertEqual(calls, {"tvmaze": 1, "apple-movies": 1})
            state = catalog_nightly.read_status(output / catalog_nightly.STATUS_FILE, "2030-06-02")
            self.assertEqual(state["sources"]["tvmaze"]["status"], "failed")
            self.assertNotIn("cycle", state["sources"]["apple-movies"])

            catalog_nightly.run_due(output, now + timedelta(minutes=30), tasks)
            self.assertEqual(calls, {"tvmaze": 1, "apple-movies": 1})
            catalog_nightly.run_due(output, now + timedelta(hours=1), tasks)
            self.assertEqual(calls, {"tvmaze": 2, "apple-movies": 1})

            evening = now.replace(hour=22)
            catalog_nightly.run_due(output, evening, tasks)
            self.assertEqual(calls, {"tvmaze": 3, "apple-movies": 2})
            catalog_nightly.run_due(output, evening + timedelta(minutes=30), tasks)
            self.assertEqual(calls, {"tvmaze": 3, "apple-movies": 2})
