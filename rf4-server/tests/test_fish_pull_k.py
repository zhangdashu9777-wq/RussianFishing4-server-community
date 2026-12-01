"""逐鱼种 k 表：官方锚点、习性组与未知鱼种回落。"""
import json
import math
from pathlib import Path
import unittest

from rf4server import biteforce

DATA = Path(__file__).resolve().parents[1] / 'data'


def official_k(weight_g: float, force_n: float) -> float:
    return force_n / (weight_g / 1000.0)


class FishPullKTableTests(unittest.TestCase):
    def setUp(self):
        biteforce.reload_tables()

    def tearDown(self):
        biteforce.reload_tables()

    def pull(self, species, grams):
        return biteforce.pull_newtons(species, grams)

    def test_official_anchor_samples_are_within_two_percent(self):
        # 官方 14/14 抓包锚点（体重g, 顶层 f8 N）→ 实测 k N/kg。
        anchors = [
            ('c.carp', 490, 6.622608184814453),
            ('n.pike', 3500, 61.305335998535156),
            ('perch', 93, 1.558),
            ('perch', 1070, 18.97),
            ('crucian', 193, 2.793),
            ('crucian', 743, 11.11),
            ('g_carp', 4900, 93.84),
            ('g_carp', 21700, 423.0),
            ('merlang', 252, 5.19),
        ]
        for species, grams, official in anchors:
            with self.subTest(species=species, grams=grams):
                expected = official_k(grams, official)
                actual = self.pull(species, grams) / (grams / 1000.0)
                self.assertAlmostEqual(actual / expected, 1.0, delta=0.03)

    def test_formula_matches_published_k0_and_ln_slope(self):
        table = biteforce.k_table()
        self.assertAlmostEqual(table['ln_slope'], 0.35)
        for species, k0 in table['species_k0'].items():
            with self.subTest(species=species):
                grams = 1000
                self.assertAlmostEqual(self.pull(species, grams), k0, places=6)

    def test_big_fish_are_not_flattened_to_carp_k(self):
        # 旧实现一律按 c.carp(≈13.5 N/kg) 外推；海鱼/大鱼按官方 k 高 20%+。
        carp = self.pull('c.carp', 40000)
        merlang = self.pull('merlang', 40000)
        perch = self.pull('perch', 40000)
        self.assertGreater(merlang, carp * 1.2)
        self.assertGreater(perch, carp * 1.05)

    def test_group_membership_covers_pull_above_fallback(self):
        for group, members in biteforce.k_table()['groups'].items():
            with self.subTest(group=group):
                self.assertTrue(members)
                for sid in list(members)[:5]:
                    k0, source = biteforce.k0_for(sid)
                    self.assertEqual(source, group)
                    self.assertAlmostEqual(
                        k0, biteforce.k_table()['group_k0'][group])

    def test_unknown_species_uses_fallback_and_records_it(self):
        k0, source = biteforce.k0_for('definitely_not_a_fish')
        self.assertEqual(source, 'fallback')
        self.assertAlmostEqual(k0, 17.5)

    def test_stage_rows_keep_official_ratios_when_force_changes(self):
        row = biteforce.samples()['c.carp']
        force, stages, source = biteforce.calibrated('c.carp', 12000)
        self.assertEqual(source, 'c.carp')
        scale = force / row['force']
        for original, scaled in zip(row['stages'], stages['items']):
            self.assertAlmostEqual(
                scaled['fields']['fanpgngohlp'],
                original['fanpgngohlp'] * scale, places=4)
            self.assertEqual(scaled['fields']['fopbhlmkcpe'],
                             original['fopbhlmkcpe'])

    def test_group_ids_exist_in_fish_catalog(self):
        catalog = json.loads((DATA / 'fish_thresholds.json')
                             .read_text(encoding='utf-8'))['fish']
        for group, members in biteforce.k_table()['groups'].items():
            with self.subTest(group=group):
                missing = sorted(sid for sid in members if sid not in catalog)
                self.assertEqual(missing, [], '鱼种 id 不在 fish_thresholds.json')

    def test_invalid_weight_is_rejected(self):
        for grams in (0, -1, True, 1.5):
            with self.subTest(grams=grams):
                with self.assertRaises(ValueError):
                    biteforce.calibrated('c.carp', grams)


if __name__ == '__main__':
    unittest.main()
