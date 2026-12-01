"""Run the original test modules that work with the public source snapshot."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
MODULES = (
    "test_catch_skill_state",
    "test_chat_cache",
    "test_fishfight",
    "test_keepnet_storage_time",
    "test_linebreak_state",
    "test_lure_state_flow",
    "test_phoenix_boolean",
    "test_phoenix_int64",
    "test_rig_push_lifecycle",
    "test_rod_ready_lifecycle",
    "test_tutorial_place_state",
    "test_vitals_protocol",
)

if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]
    suite = unittest.defaultTestLoader.loadTestsFromNames(MODULES)
    result = unittest.TextTestRunner().run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
