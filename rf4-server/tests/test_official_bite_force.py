"""Sanitized official coefficients and outgoing bite packets, no live saves."""
import copy
import json
import math
from pathlib import Path
import unittest

from rf4server import bitefish, biteforce, dtomodel, fishfight, items


class OfficialBiteForceTests(unittest.TestCase):
    def setUp(self):
        data = Path(__file__).resolve().parents[1] / 'data'
        self.template = bytes.fromhex(json.loads((data/'templates/push.json').read_text())['14/14']['payload'])
        self.cfg = json.loads((data/'bite_fish.json').read_text())
        self.cfg.update(raw_sample=False, species='n.pike', weight_g=3500,
                        physical_weight_g=3500, length_m=.681, fish_size=2,
                        behaviour_scale=0, behaviour={})

    def packet(self, grams, distance):
        cfg = dict(self.cfg, weight_g=grams, physical_weight_g=grams)
        raw = bitefish.rewrite_bite(self.template, b'R'*16, cfg, b'F'*16, b'H'*16,
                                    distance=distance, rig_factor=.6737)
        body,end = dtomodel.decode_body(items.layouts(),27,raw,29)
        _,original_end=dtomodel.decode_body(items.layouts(),27,self.template,29)
        self.assertEqual(raw[end:], self.template[original_end:])
        self.assertEqual(dtomodel.encode_body(items.layouts(),27,body),raw[29:end])
        return raw,body

    def test_official_pike_reference_is_reproduced_without_reusing_identity(self):
        _,body = self.packet(3500,80)
        # k 表口径：3.5kg × (17.3 + 0.35·ln3.5) = 62.08N。官方 3500g 样本
        # 是 61.31N（种内 k 有 ±3% 抖动），这里要求落在样本 ±2% 内。
        self.assertAlmostEqual(body['fanpgngohlp'],62.084634636406825,places=4)
        self.assertAlmostEqual(body['fanpgngohlp'],61.305335998535156,delta=1.5)
        self.assertEqual(body['cahhdnicmbn'],b'F'*16)
        self.assertEqual(body['cakmkehfkfk'],b'H'*16)
        stages=body['hcehpnihaia']['items']
        first=next(x['fields'] for x in stages if x['fields']['fopbhlmkcpe']==100)
        # 行 100 的力 = 样本 61.004353 × (pull / 样本顶层 61.305336)
        self.assertAlmostEqual(first['fanpgngohlp'],61.77982517873196,places=4)
        self.assertEqual(len(stages),12)

    def test_cast_distance_does_not_change_fish_force_or_stage_physics(self):
        raw,_=self.packet(12000,2.5)
        for distance in (None,5,80,150,250):
            with self.subTest(distance=distance):
                actual,body=self.packet(12000,distance)
                self.assertEqual(actual,raw)
                # 12kg × (17.3 + 0.35·ln12) = 218.04N
                self.assertAlmostEqual(body['fanpgngohlp'],218.0366079291096,places=3)
                self.assertEqual(body['daknlhmlpbj'],12000)

    def test_small_fish_force_scales_with_mass_not_a_large_fish_or_cast(self):
        for grams in (53,63,186,500):
            with self.subTest(grams=grams):
                _,body=self.packet(grams,80)
                w_kg=grams/1000.0
                expected=w_kg*(17.3+0.35*math.log(w_kg))
                self.assertAlmostEqual(body['fanpgngohlp'],expected,places=6)
                self.assertEqual(body['daknlhmlpbj'],grams)
                self.assertLess(body['fanpgngohlp'],10)
                # 单位体重的拉力随体重缓升（官方 k(w) 斜率），不再严格线性。
                self.assertLess(body['fanpgngohlp'],61.305335998535156*grams/3500)

    def test_all_reference_stage_non_force_fields_survive_mass_scaling(self):
        before=copy.deepcopy(biteforce.samples())
        k_table=copy.deepcopy(biteforce.k_table())
        for sid,row in before.items():
            grams=row['weight_g']*2
            force,stages,source=biteforce.calibrated(sid,grams)
            self.assertEqual(source,sid)
            scale=force/row['force']
            w_kg=grams/1000.0
            k0=biteforce.k0_for(sid)[0]
            self.assertAlmostEqual(force,w_kg*(k0+0.35*math.log(w_kg)),places=6)
            for original,scaled in zip(row['stages'],stages['items']):
                for name,value in original.items():
                    expected=(value*scale if name in ('cpglhiegahi','fanpgngohlp')
                              else value)
                    self.assertEqual(scaled['fields'][name],expected)
        self.assertEqual(biteforce.samples(),before)
        self.assertEqual(biteforce.k_table(),k_table)

    def test_unknown_species_fallback_is_explicit_and_does_not_change_identity(self):
        force,_,source=biteforce.calibrated('not-observed',490)
        # 2026-11-14 起未知鱼种按习性曲线池（default crucian），不再是 c.carp 样本。
        self.assertEqual(source,'crucian')
        # fallback K0 17.5（官方 14 种中位），不再是 c.carp 的 13.5：
        # 0.49 × (17.5 + 0.35·ln0.49) = 8.453N
        self.assertAlmostEqual(force,8.452660494229015,places=6)
        self.assertEqual(biteforce.k0_for('not-observed'),(17.5,'fallback'))
        for grams in (0,-1,True,1.5,10**400):
            with self.subTest(grams=str(grams)[:20]), self.assertRaises((ValueError,OverflowError)):
                biteforce.calibrated('n.pike',grams)

    def test_giant_fish_can_exceed_design_and_equipment_without_flattening_phases(self):
        cfg = dict(self.cfg, species='cetorhinus_m', weight_g=6270408,
                   physical_weight_g=6270408, fight_plan=fishfight.plan('cetorhinus_m',6270408))
        raw = bitefish.rewrite_bite(self.template,b'R'*16,cfg,b'F'*16,b'H'*16,distance=80)
        body,_=dtomodel.decode_body(items.layouts(),27,raw,29)
        values=[body['fanpgngohlp']] + [r['fields'][n] for r in body['hcehpnihaia']['items']
                  for n in ('cpglhiegahi','fanpgngohlp')]
        ceiling=cfg['fight_plan']['peak_kgf']*9.80665
        self.assertGreater(max(values),ceiling)
        # 6270.4kg × (17.5 + 0.35·ln6270.4) = 128921N（fallback k，无样本鱼种）
        self.assertAlmostEqual(body['fanpgngohlp'],128921.2115509577,delta=0.02)
        self.assertEqual(body['daknlhmlpbj'],6270408)
        self.assertLess(min(values),max(values))


if __name__=='__main__':
    unittest.main()
