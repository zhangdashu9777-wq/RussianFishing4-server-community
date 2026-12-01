import importlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
from rf4server import dtomodel, items
from rf4server.handlers import Handlers, PlayerSession
from rf4server.templates import Templates
from rf4state import accounts, corf, dbutil, inventory, specimens


def request(recipe, fish, coupon=None):
    def s8(s):
        b=s.encode('utf8'); return bytes([len(b)])+b
    def slot(name, guid, sid):
        return b'\x01'+struct.pack('<I',9)+s8(name)+guid+s8(sid)
    mats=slot('bait_fishForCut',fish,'crucian')
    if coupon: mats+=slot('mat_coupon_chuchelo',coupon,'coupon_chuchelo')
    return (b'\x01\x00\x01'+struct.pack('<I',8)+s8(recipe)
            +b'\x03\x0211\x00\x00'+b'\x03\x0211'+struct.pack('<H',1+bool(coupon))+mats
            +b'\x00\xff\xff'+struct.pack('<i',0)+b'\x00')


class SpecimenTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='rf4-specimens-')
        self.patches=[]
        for p in (Path(__file__).resolve().parents[1]/'rf4state').glob('*.py'):
            m=importlib.import_module('rf4state.'+p.stem)
            if hasattr(m,'DB'):
                self.patches.append(patch.object(m,'DB',str(Path(self.temp.name)/'accounts.db')))
        for p in self.patches: p.start()
        self.uid=accounts.create('Taxidermy tester')
        inventory.clear(self.uid)
        accounts.set_money(self.uid,1000000); accounts.set_gold(self.uid,1000)
        self.h=Handlers(Templates()); self.s=PlayerSession('specimen-offline',self.uid,'Tester',2)
        self.fish=(123).to_bytes(16,'little'); self.add_fish()

    def add_fish(self):
        corf.conn().execute('INSERT OR IGNORE INTO corf(userid,guid,system_id,weight_g,length_m,fish_size,place,caught_at) VALUES(?,?,?,?,?,?,?,?)',
                            (self.uid,self.fish,'crucian',900,.4,3,'level_001_lake',1700000000)); corf.conn().commit()

    def tearDown(self):
        dbutil.close_cached()
        for p in reversed(self.patches): p.stop()
        self.temp.cleanup()

    def make(self,recipe='craft_fish_board_s_01',coupon=None):
        return self.h._cook(self.s,request(recipe,self.fish,coupon))

    def test_native_quote_then_craft_all_prices_without_early_charge(self):
        cases = [('board_s', 80000, 0), ('board_m', 160000, 0),
                 ('board_l', 320000, 0), ('stand_xl', 0, 100), ('ceil_xxl', 0, 200)]
        for suffix, silver, gold in cases:
            with self.subTest(suffix=suffix):
                self.add_fish()
                recipe = 'craft_fish_' + suffix + '_01'
                before = (accounts.get_money(self.uid), accounts.get_gold(self.uid))
                for _ in range(2):
                    reply = self.h.handle('9/4', request(recipe, self.fish), self.s)
                    _, obj, end = dtomodel.decode_value(items.layouts(), reply)
                    self.assertEqual((obj['type'], end), (501, len(reply)))
                    f = obj['fields']
                    self.assertEqual((f['obcephkkfhi'], f['hklkfdfoloi']), (silver, gold))
                    self.assertEqual(f['nhjofmmmngl'], recipe)
                    self.assertEqual((accounts.get_money(self.uid), accounts.get_gold(self.uid)), before)
                    self.assertIsNotNone(corf.conn().execute('SELECT 1 FROM corf WHERE guid=?', (self.fish,)).fetchone())
                self.assertEqual(self.h.handle('9/1', request(recipe, self.fish), self.s)[5], 1)
                self.assertEqual((accounts.get_money(self.uid), accounts.get_gold(self.uid)),
                                 (before[0] - silver, before[1] - gold))

    def test_quote_coupon_and_invalid_ownership(self):
        from rf4server.handlers import RpcError
        coupon, _ = inventory.add_purchase(self.uid, 'coupon_chuchelo', qty=2)
        reply = self.h.handle('9/4', request('craft_fish_ceil_xxl_01', self.fish, coupon), self.s)
        _, obj, _ = dtomodel.decode_value(items.layouts(), reply)
        self.assertEqual((obj['fields']['obcephkkfhi'], obj['fields']['hklkfdfoloi']), (0, 0))
        self.assertEqual(inventory.find_by_guid(self.uid, coupon)['count'], 2)
        for fish, token in [(b'x'*16, None), (self.fish, b'z'*16)]:
            with self.assertRaises(RpcError):
                self.h.handle('9/4', request('craft_fish_board_s_01', fish, token), self.s)
        other = accounts.create('Foreign fish owner')
        corf.conn().execute('UPDATE corf SET userid=?', (other,)); corf.conn().commit()
        with self.assertRaises(RpcError):
            self.h.handle('9/4', request('craft_fish_board_s_01', self.fish), self.s)

    def test_five_prices_delivery_source_and_relogin(self):
        recipes=['craft_fish_board_s_01','craft_fish_board_m_01','craft_fish_board_l_01','craft_fish_stand_xl_01','craft_fish_ceil_xxl_01']
        for recipe,(currency,price) in zip(recipes,specimens.PRICES.values()):
            with self.subTest(recipe=recipe):
                self.add_fish()
                old=(accounts.get_money(self.uid),accounts.get_gold(self.uid))
                reply=self.make(recipe)
                self.assertEqual(reply[:6],b'\x01'+struct.pack('<I',803)+b'\x01')
                self.assertEqual((accounts.get_money(self.uid),accounts.get_gold(self.uid)),
                                 (old[0]-price if currency=='money' else old[0],old[1]-price if currency=='gold' else old[1]))
                self.assertIsNone(corf.conn().execute('SELECT 1 FROM corf WHERE userid=? AND guid=?',(self.uid,self.fish)).fetchone())
                rows=[r for r in inventory.list_items(self.uid) if r['item_id']==recipe[len('craft_'):]]
                self.assertEqual(len(rows),1)
                guid=bytes(rows[0]['guid']); dbutil.close_cached()
                element=self.h._element_for_guid(self.s,guid)
                self.assertIsNotNone(element)
                self.assertIn(guid,{g for g,_,_ in self.h._pushable_items(self.uid)})
                self.assertIsNone(items.build_element(rows[0]["item_id"],guid))
                kind,obj,end=dtomodel.decode_value(items.layouts(),element)
                self.assertEqual(end,len(element)); self.assertEqual(obj['type'],13001)
                fish=obj['fields']['peipahjmida']
                self.assertEqual(fish['type'],25)
                self.assertEqual(fish['fields']['cahhdnicmbn'],self.fish)
                self.assertEqual(fish['fields']['daknlhmlpbj'],900)
                self.assertEqual(self.make(recipe)[5],0)

    def test_concurrent_requests_charge_and_deliver_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from rf4server import craft
        rec=craft.recipe('craft_fish_board_s_01')
        def run(_):
            try:
                return specimens.craft(self.uid,rec,self.fish,'crucian',None,'',lambda *args: b'ok') is not None
            finally:
                dbutil.close_cached()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(run,range(2))),1)
        self.assertEqual(accounts.get_money(self.uid),920000)
        self.assertEqual(len(inventory.list_items(self.uid)),1)

    def test_all_52_native_recipes_have_one_of_five_prices(self):
        from rf4server import craft
        recipes=[r for r in craft.recipes().values() if r.get('s58') in specimens.PRICES]
        self.assertEqual(len(recipes),52)
        for rec in recipes:
            self.assertEqual(items.item_definition(rec['product'])[1],items.SPECIMEN_CLASS)
            self.assertEqual(items.class_type(items.SPECIMEN_CLASS),13001)

    def test_insufficient_funds_preserve_fish(self):
        for recipe in ['craft_fish_board_s_01','craft_fish_stand_xl_01']:
            accounts.set_money(self.uid,0); accounts.set_gold(self.uid,0)
            self.assertEqual(self.make(recipe)[5],0)
            self.assertEqual(len(inventory.list_items(self.uid)),0)
            self.assertIsNotNone(corf.conn().execute('SELECT 1 FROM corf WHERE guid=?',(self.fish,)).fetchone())

    def test_coupon_is_optional_and_waives_payment(self):
        coupon,_=inventory.add_purchase(self.uid,'coupon_chuchelo'); accounts.set_money(self.uid,0)
        self.assertEqual(self.make(coupon=coupon)[5],1)
        self.assertIsNone(inventory.find_by_guid(self.uid,coupon))
        self.assertEqual(accounts.get_money(self.uid),0)

    def test_foreign_fish_and_fake_coupon_are_rejected(self):
        other=accounts.create('Other angler')
        corf.conn().execute('UPDATE corf SET userid=?',(other,)); corf.conn().commit()
        self.assertEqual(self.make()[5],0)
        corf.conn().execute('UPDATE corf SET userid=?',(self.uid,)); corf.conn().commit()
        self.assertEqual(self.make(coupon=b'x'*16)[5],0)
        self.assertEqual(accounts.get_money(self.uid),1000000)
        self.assertEqual(len(inventory.list_items(self.uid)),0)

    def test_stacked_coupon_refresh_and_late_encoding_failure_are_atomic(self):
        coupon, _ = inventory.add_purchase(self.uid, 'coupon_chuchelo', qty=2)
        with patch.object(self.h, '_result_response', side_effect=ValueError('late encode failure')):
            with self.assertRaisesRegex(ValueError, 'late encode failure'):
                self.make(coupon=coupon)
        self.assertEqual(inventory.find_by_guid(self.uid, coupon)['count'], 2)
        self.assertEqual((accounts.get_money(self.uid), accounts.get_gold(self.uid)), (1000000, 1000))
        self.assertEqual(len(inventory.list_items(self.uid)), 1)
        self.assertIsNotNone(corf.conn().execute('SELECT 1 FROM corf WHERE guid=?', (self.fish,)).fetchone())
        self.assertEqual(self.make(coupon=coupon)[5], 1)
        self.assertEqual(inventory.find_by_guid(self.uid, coupon)['count'], 1)

    def test_encoding_failure_rolls_back_coupon_item_and_fish(self):
        coupon,_=inventory.add_purchase(self.uid,'coupon_chuchelo')
        with patch.object(items,'build_element',side_effect=ValueError('encoding failure')):
            with self.assertRaises(ValueError): self.make(coupon=coupon)
        self.assertIsNotNone(inventory.find_by_guid(self.uid,coupon))
        self.assertEqual(len(inventory.list_items(self.uid)),1)
        self.assertEqual(accounts.get_money(self.uid),1000000)
        self.assertIsNotNone(corf.conn().execute('SELECT 1 FROM corf WHERE guid=?',(self.fish,)).fetchone())

if __name__=='__main__': unittest.main()
