"""Cold custom definitions and bonus repair regressions, without a client."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from rf4server import customparts
from tools import restore_def_bonus_array as restore


class CustomDefinitionCacheTests(unittest.TestCase):
    def test_template_file_is_shared_and_reloaded_when_changed(self):
        with tempfile.TemporaryDirectory(prefix="rf4-custom-ext-") as directory:
            source = Path(directory) / "item_defs_full.json"
            source.write_text(json.dumps({"items": [{"s50": "fixture", "ext": ["0x01"]}]}), encoding="utf8")
            with patch.object(customparts, "DATA_DIR", directory), \
                    patch.object(customparts, "_official_defs", return_value={"fixture": [1, 9]}), \
                    patch.object(customparts, "_full_ext_key", None), \
                    patch.object(customparts, "_full_ext_cache", {}), \
                    patch.object(customparts.json, "load", wraps=json.load) as reads:
                first = customparts._template_ext({"template": "fixture"})
                first[0] = "changed by caller"
                for _ in range(10):
                    self.assertEqual(customparts._template_ext({"template": "fixture"})[0], "0x01")
                self.assertEqual(reads.call_count, 1)
                source.write_text(json.dumps({"items": [{"s50": "fixture", "ext": ["0x1234"]}]}), encoding="utf8")
                self.assertEqual(customparts._template_ext({"template": "fixture"})[0], "0x1234")
                self.assertEqual(reads.call_count, 2)


class BonusRestorationTests(unittest.TestCase):
    def test_wrong_fraction_is_repaired_and_second_run_is_idempotent(self):
        rows = [[3, 9, True]]
        incorrect = copy.deepcopy(restore.bonus_array(rows))
        incorrect["items"][0]["fields"]["kdhkgjcjpel"] = 25.0
        with tempfile.TemporaryDirectory(prefix="rf4-bonus-repair-") as directory:
            full, defs = Path(directory) / "full.json", Path(directory) / "defs.json"
            full.write_text(json.dumps({"items": [{"s50": "fixture", "arr38": rows}]}), encoding="utf8")
            defs.write_text(json.dumps({"items": [{"sys": "fixture", "fields": {restore.ARRAY_FIELD: incorrect}}]}), encoding="utf8")
            command = [sys.executable, "-X", "utf8", restore.__file__, "--full", str(full), "--defs", str(defs)]
            subprocess.run(command, check=True, capture_output=True)
            repaired = defs.read_bytes()
            array = json.loads(repaired)["items"][0]["fields"][restore.ARRAY_FIELD]
            self.assertEqual(array["items"][0]["fields"]["kdhkgjcjpel"], 0.25)
            subprocess.run(command, check=True, capture_output=True)
            self.assertEqual(defs.read_bytes(), repaired)


if __name__ == "__main__":
    unittest.main()
