package main

import (
	"bytes"
	"encoding/hex"
	"testing"
)

func rigArgs(fields ...any) []byte {
	b := []byte{byte(len(fields)), 0}
	for _, v := range fields {
		switch x := v.(type) {
		case []byte:
			b = append(append(b, 12), x...)
		case int:
			b = le.AppendUint32(append(b, 13), uint32(x))
		case string:
			b = append(b, 20, byte(len(x)))
			b = append(b, x...)
		case nil:
			b = append(b, 0)
		}
	}
	return append(b, 0)
}

func TestRigSwapAndDetachment(t *testing.T) {
	s := testService(t)
	user, err := s.accounts.register("rigger", "Rig", "hash")
	if err != nil {
		t.Fatal(err)
	}
	db := s.accounts.db
	exec := func(q string, p ...any) {
		t.Helper()
		if _, e := db.Exec(q, p...); e != nil {
			t.Fatal(e)
		}
	}
	scalar := func(q string, p ...any) int {
		t.Helper()
		var n int
		if e := db.QueryRow(q, p...).Scan(&n); e != nil {
			t.Fatal(e)
		}
		return n
	}
	guid := func(q string, p ...any) []byte {
		t.Helper()
		var g []byte
		if e := db.QueryRow(q, p...).Scan(&g); e != nil {
			t.Fatal(e)
		}
		return g
	}
	rig := func(sub byte, args ...any) ([]byte, []serverPush) {
		t.Helper()
		b, p, e := s.rigCall(user, sub, rigArgs(args...))
		if e != nil {
			t.Fatal(e)
		}
		return b, p
	}
	rod, second, hook, aux := randomBytes(16), randomBytes(16), randomBytes(16), randomBytes(16)
	for _, g := range [][]byte{rod, second} {
		exec("INSERT INTO inventory(userid,item_id,guid,count,bought_at) VALUES(?,'spin_10001_S60L',?,1,1)", user, g)
	}
	for _, g := range [][]byte{hook, aux} {
		exec("INSERT INTO inventory(userid,item_id,guid,count,bought_at) VALUES(?,'c_hook_20712',?,1,1)", user, g)
	}
	if _, e := s.call(user, 4, 1, []byte{1, 0, 13, 0, 0, 0, 0, 0}); e != nil {
		t.Fatal(e)
	}
	stock := guid("SELECT guid FROM inventory WHERE userid=? AND item_id='bloodworm' ORDER BY count DESC LIMIT 1", user)
	count := func(g []byte) int {
		return scalar("SELECT coalesce(sum(count),0) FROM inventory WHERE userid=? AND guid=?", user, g)
	}
	start := count(stock)
	component := func(rod []byte, slot int) []byte {
		var id string
		e := db.QueryRow("SELECT json_extract(j.value,'$[1]') FROM rod_rigs r,json_each(r.comps) j WHERE userid=? AND rod_guid=? AND json_extract(j.value,'$[2]')=?", user, rod, slot).Scan(&id)
		if e != nil {
			t.Fatal(e)
		}
		g, e := hex.DecodeString(id)
		if e != nil {
			t.Fatal(e)
		}
		return g
	}
	exec("INSERT INTO item_maker VALUES(?,?,'Original')", user, stock)
	if b, p := rig(2, 0, rod, 0, stock, 350); len(p) != 1 || !bytes.Contains(b, rod) || !bytes.Contains(b, stock) {
		t.Fatal("mount receipt")
	}
	bait := component(rod, 350)
	if bytes.Equal(stock, bait) || count(stock) != start-1 || count(bait) != 1 || scalar("SELECT count(*) FROM item_maker WHERE guid=? AND name='Original'", bait) != 1 {
		t.Fatal("split", count(bait))
	}
	b, _ := rig(2, 0, rod, 0, stock, 350)
	if !bytes.Equal(component(rod, 350), bait) || count(stock) != start-1 || !bytes.Contains(b, bait) || !bytes.Contains(b, stock) {
		t.Fatal("retry did not acknowledge the originally mounted bait")
	}
	inspect := func(item []byte) []byte {
		t.Helper()
		b, e := s.call(user, 4, 5, append(append([]byte{2, 0, 13, 0, 0, 0, 0, 6, 1, 0}, item...), 0))
		if e != nil {
			t.Fatal(e)
		}
		return b
	}
	if !bytes.Contains(inspect(bait), rod) {
		t.Fatal("parent did not survive backpack reload")
	}
	rig(2, 0, rod, 0, hook, 250)
	rig(2, 0, rod, 0, aux, 1001)
	rig(3, 0, rod, 12, aux, 1001)
	if !bytes.Equal(component(rod, 350), bait) {
		t.Fatal("removing auxiliary hook detached main bait")
	}
	exec("CREATE TRIGGER fail_change BEFORE UPDATE OF comps ON rod_rigs BEGIN SELECT RAISE(ABORT,'test'); END")
	if _, p, e := s.rigCall(user, 2, rigArgs(0, second, 0, stock, 351)); e == nil || len(p) != 0 || count(stock) != start-1 {
		t.Fatal("partial split")
	}
	exec("DROP TRIGGER fail_change")
	b, p := rig(3, 0, rod, 12, hook, 250)
	if !bytes.Contains(b, bait) || len(p) != 2 || !bytes.HasPrefix(p[0].payload, []byte{3, 3, '5', '2', '4', 1, 0, 6}) || p[0].sub != 21 || count(bait) != 0 || count(stock) != start {
		t.Fatal("detached bait did not return to original stack")
	}
	rig(2, 0, rod, 0, bait, 350)
	fresh := component(rod, 350)
	rig(3, 0, rod, 27, bait, 350)
	if !bytes.Equal(component(rod, 350), fresh) {
		t.Fatal("late removal cleared replacement")
	}
	rig(2, 0, rod, 0, hook, 250)
	rig(2, 0, rod, 0, stock, 351)
	secondBait := component(rod, 351)
	b, p = rig(2, 0, second, 0, hook, 250)
	if len(p) != 2 || p[0].sub != 21 || p[1].sub != 22 || !bytes.Contains(p[0].payload, fresh) || !bytes.Contains(p[0].payload, secondBait) ||
		!bytes.Contains(b, rod) || !bytes.Contains(b, second) || count(stock) != start || count(fresh) != 0 || count(secondBait) != 0 ||
		!bytes.Equal(component(second, 250), hook) || scalar("SELECT count(*) FROM rod_rigs r,json_each(r.comps) c WHERE userid=? AND rod_guid=? AND json_extract(c.value,'$[2]') IN (250,350,351)", user, rod) != 0 {
		t.Fatal("main hook transfer did not release both baits, restore stock, and update both rods")
	}
	rig(2, 0, rod, 0, aux, 1001)
	b, _ = rig(2, 0, second, 0, aux, 1001)
	if !bytes.Contains(b, rod) || !bytes.Contains(b, second) || bytes.Contains(inspect(aux), rod) || !bytes.Contains(inspect(aux), second) {
		t.Fatal("move across rods")
	}
	// The last unit keeps the stack's original GUID. Once it is mounted
	// elsewhere, selecting it is a move even if this slot holds its sibling.
	pair := randomBytes(16)
	exec("INSERT INTO inventory(userid,item_id,guid,count,bought_at) VALUES(?,'bloodworm',?,2,1)", user, pair)
	exec("INSERT INTO item_maker VALUES(?,?,'Pair')", user, pair)
	rig(2, 0, rod, 0, pair, 350)
	child := component(rod, 350)
	rig(2, 0, second, 0, pair, 351)
	if bytes.Equal(child, pair) || !bytes.Equal(component(second, 351), pair) {
		t.Fatal("failed to mount the two units on separate rods")
	}
	b, _ = rig(2, 0, rod, 0, pair, 350)
	if !bytes.Equal(component(rod, 350), pair) || !bytes.Contains(b, second) || bytes.Contains(inspect(child), rod) || count(child) != 1 {
		t.Fatal("moving the mounted last unit was mistaken for a retry")
	}
	rig(1, 0, rod, 24)
	rig(6, 0, rod, 2)
	rig(5, 0, rod, "ef_quiv_sens_0.25")
	for sub, value := range map[byte]int{12: 175, 13: 35, 14: 25, 15: 42} {
		b, p := rig(sub, rod, value)
		if !bytes.Equal(b, emptyRigReply) || len(p) != 0 {
			t.Fatal("unsolicited rebuild", sub)
		}
	}
	if _, _, e := s.rigCall(user, 14, rigArgs(rod, 30)); e == nil {
		t.Fatal("illegal drag")
	}
	if !bytes.Contains(inspect(rod), []byte("ef_quiv_sens_0.25")) || scalar("SELECT json_extract(extra,'$.mount') FROM rod_rigs WHERE userid=? AND rod_guid=?", user, rod) != 2 || scalar("SELECT json_extract(extra,'$.settings.cneblbfjidi') FROM rod_rigs WHERE userid=? AND rod_guid=?", user, rod) != 25 {
		t.Fatal("rig settings lost")
	}
	if _, _, e := s.rigCall(user+1, 14, rigArgs(rod, 20)); e == nil {
		t.Fatal("foreign rod")
	}
}

func TestRigSettingsPreserveLegacyInventory(t *testing.T) {
	s := testService(t)
	user, err := s.accounts.register("settings", "Settings", "hash")
	if err != nil {
		t.Fatal(err)
	}
	db := s.accounts.db
	exec := func(q string, args ...any) {
		t.Helper()
		if _, err := db.Exec(q, args...); err != nil {
			t.Fatal(err)
		}
	}
	rod, damaged, hook := randomBytes(16), randomBytes(16), randomBytes(16)
	for _, id := range [][]byte{rod, damaged} {
		exec("INSERT INTO inventory(userid,item_id,guid,count,bought_at) VALUES(?,'spin_10001_S60L',?,1,1)", user, id)
	}
	legacy := `[["12","` + hex.EncodeToString(hook) + `","250"]]`
	exec("INSERT INTO rod_rigs(userid,rod_guid,rig_type,comps,extra,at) VALUES(?,?,24,?, ?,1)", user, rod, legacy, `{"line":null,"reel":null,"settings":{"mbkplnbfajf":32},"mount":2}`)
	exec("INSERT INTO rod_rigs(userid,rod_guid,rig_type,comps,extra,at) VALUES(?,?,24,?,'{}',1)", user, damaged, `[[12,"1234",250]]`)
	first, second := randomBytes(16), randomBytes(16)
	for i, id := range [][]byte{first, second} {
		exec("INSERT INTO inventory(userid,item_id,guid,count,bought_at) VALUES(?,'worm_01',?,?,1)", user, id, 3-i)
	}
	reply, pushes, err := s.rigCall(user, 14, rigArgs(rod, 20))
	if err != nil || !bytes.Equal(reply, emptyRigReply) || len(pushes) != 0 {
		t.Fatal("setting a healthy rod failed", err)
	}
	var raw string
	var drag, otherSetting, mount int
	if err = db.QueryRow("SELECT comps,json_extract(extra,'$.settings.cneblbfjidi'),json_extract(extra,'$.settings.mbkplnbfajf'),json_extract(extra,'$.mount') FROM rod_rigs WHERE userid=? AND rod_guid=?", user, rod).Scan(&raw, &drag, &otherSetting, &mount); err != nil || raw != legacy || drag != 20 || otherSetting != 32 || mount != 2 {
		t.Fatal("settings changed other saved fields", err, raw)
	}
	for i, id := range [][]byte{first, second} {
		var count int
		if err = db.QueryRow("SELECT count FROM inventory WHERE userid=? AND guid=?", user, id).Scan(&count); err != nil || count != 3-i {
			t.Fatal("changing drag changed free bait", err, count)
		}
	}
	comps, err := savedComponents(raw)
	if err != nil || len(comps) != 1 || comps[0].class != 12 || comps[0].slot != 250 || !bytes.Equal(comps[0].guid[:], hook) {
		t.Fatal("legacy component did not load", err)
	}
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	r := castReader{tx, user, &s.catalog.cast, s.accounts.classes}
	item, err := r.item(rod)
	if err != nil {
		t.Fatal(err)
	}
	cast, err := r.rig(rod, item)
	if err != nil || len(cast.comps) != 1 || !bytes.Equal(cast.comps[0].id, hook) || cast.comps[0].slot != 250 {
		t.Fatal("legacy component missing from cast", err)
	}
}

func TestRigWearAndReelIdentity(t *testing.T) {
	s := testService(t)
	user, e := s.accounts.register("wear", "Wear", "hash")
	if e != nil {
		t.Fatal(e)
	}
	var rod, reel, line []byte
	for _, i := range s.catalog.backpack.Starter["worm_01"] {
		g := i.Raw[i.GUID : i.GUID+16]
		switch s.accounts.classes[i.ID] {
		case 3:
			rod = g
		case 6:
			reel = g
		case 11:
			line = g
		}
	}
	if rod == nil || reel == nil || line == nil {
		t.Fatal("missing starter components")
	}
	exec := func(q string, p ...any) {
		t.Helper()
		if _, e := s.accounts.db.Exec(q, p...); e != nil {
			t.Fatal(e)
		}
	}
	exec("INSERT INTO item_wear VALUES(?,?,'reel.gear',30000,0,1)", user, reel)
	if _, p, e := s.rigCall(user, 2, rigArgs(0, rod, 0, reel, 0)); e == nil || len(p) != 0 {
		t.Fatal("worn reel accepted")
	}
	exec("UPDATE item_wear SET used=0,broken=1")
	if _, _, e := s.rigCall(user, 2, rigArgs(0, rod, 0, reel, 0)); e == nil {
		t.Fatal("broken reel accepted")
	}
	exec("UPDATE item_wear SET broken=0")
	if _, _, e := s.rigCall(user, 2, rigArgs(0, rod, 0, reel, 0)); e != nil {
		t.Fatal(e)
	}
	if _, _, e := s.rigCall(user, 2, rigArgs(0, rod, 0, line, 0)); e != nil {
		t.Fatal(e)
	}
	b, _, e := s.rigCall(user, 4, rigArgs(0, reel))
	if e != nil || !bytes.Contains(b, rod) {
		t.Fatal("unmount by reel GUID", e)
	}
	var remaining string
	if e = s.accounts.db.QueryRow("SELECT json_extract(extra,'$.line') FROM rod_rigs WHERE rod_guid=? AND json_extract(extra,'$.reel') IS NULL", rod).Scan(&remaining); e != nil || remaining != hex.EncodeToString(line) {
		t.Fatal("reel removal cleared line", e)
	}
}
func TestRigRentalSplitAndMerge(t *testing.T) {
	s := testService(t)
	user, e := s.accounts.register("rental", "Rental", "hash")
	if e != nil {
		t.Fatal(e)
	}
	db := s.accounts.db
	exec := func(q string, args ...any) {
		t.Helper()
		if _, e := db.Exec(q, args...); e != nil {
			t.Fatal(e)
		}
	}
	root, g := randomBytes(16), randomBytes(16)
	exec("INSERT INTO fishing_tour_assets(userid,place,grant_id,slot,asset_guid,item_id,count,created_at,revoked_at,root_slot,replaceable) VALUES(?,'lake','lease','bait',?,'bloodworm',2,1,NULL,'bait',1)", user, root)
	exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,'bloodworm',2,1)", user, root)
	exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,'spin_10001_S60MH',1,1)", user, g)
	if _, _, e = s.rigCall(user, 2, rigArgs(0, g, 0, root, 350)); e != nil {
		t.Fatal(e)
	}
	var child []byte
	if e = db.QueryRow("SELECT asset_guid FROM fishing_tour_assets WHERE userid=? AND grant_id='lease' AND root_slot='bait' AND replaceable=0 AND revoked_at IS NULL", user).Scan(&child); e != nil {
		t.Fatal(e)
	}
	// Only one unit remains in the source stack when this request is retried.
	if b, _, err := s.rigCall(user, 2, rigArgs(0, g, 0, root, 350)); err != nil || !bytes.Contains(b, child) {
		t.Fatal("retry replaced a rental child with its root", err)
	}
	if _, _, e = s.rigCall(user, 3, rigArgs(0, g, 27, child, 350)); e != nil {
		t.Fatal(e)
	}
	var n int
	if e = db.QueryRow("SELECT count FROM inventory WHERE userid=? AND guid=?", user, root).Scan(&n); e != nil || n != 2 {
		t.Fatal("lease root units", e, n)
	}
	if e = db.QueryRow("SELECT count(*) FROM fishing_tour_assets WHERE userid=? AND asset_guid=? AND revoked_at IS NOT NULL", user, child).Scan(&n); e != nil || n != 1 {
		t.Fatal("rental child", e, n)
	}
}
