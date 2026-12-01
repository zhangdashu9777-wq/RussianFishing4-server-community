package main

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"sync"
	"testing"
	"time"
)

type pushed struct {
	main, sub byte
	payload   []byte
}

func waitPush(t *testing.T, ch chan pushed, within time.Duration) pushed {
	t.Helper()
	select {
	case p := <-ch:
		return p
	case <-time.After(within):
		t.Fatal("no 14/14 push")
	}
	return pushed{}
}

func biteReport(rod, fish []byte, state byte) []byte {
	b := append([]byte{3, 0, 0x0c}, rod...)
	b = append(append(b, 0x0c), fish...)
	return append(append(b, 1, 0x18, 0, 0, 0, state), make([]byte, 12)...)
}

func TestBiteTimerAcknowledgementAndRearm(t *testing.T) {
	s := testService(t)
	ch := make(chan pushed, 8)
	f := newFishing(s, nil, 77)
	f.unbaited = true // timer mechanics, not the bait plan
	f.push = func(main, sub byte, payload []byte) error {
		ch <- pushed{main, sub, payload}
		return nil
	}
	rod := bytes.Repeat([]byte{0xab}, 16)
	hook := bytes.Repeat([]byte{0xcd}, 16)
	f.rods[string(rod)] = &rodBite{inWater: true, castAt: time.Now().Add(-time.Minute), dist: 25}
	f.schedule(rod, rodGear{1, hook}, 0, scheduleOpts{})
	p := waitPush(t, ch, 3*time.Second)
	if p.main != 14 || p.sub != 14 || !bytes.Equal(p.payload[8:24], rod) || le.Uint32(p.payload[25:]) != 27 {
		t.Fatalf("unexpected push %d/%d % x", p.main, p.sub, p.payload[:30])
	}
	fish := p.payload[29:45]
	// Reports for another fish or rod are ignored.
	f.event(biteReport(rod, bytes.Repeat([]byte{1}, 16), 8))
	f.event(biteReport(bytes.Repeat([]byte{2}, 16), fish, 8))
	f.mu.Lock()
	if f.rods[string(rod)].accepted != nil && !f.rods[string(rod)].silent {
		t.Fatal("foreign report accepted the fish")
	}
	f.mu.Unlock()
	f.event(biteReport(rod, fish, 8))
	time.Sleep(time.Second)
	f.mu.Lock()
	st := f.rods[string(rod)]
	if st.accepted == nil || st.silent || !bytes.Equal(st.accepted.GUID, fish) {
		t.Fatal("state 8 did not keep the pushed fish")
	}
	f.mu.Unlock()
	select {
	case <-ch:
		t.Fatal("accepted fish was pushed again")
	default:
	}
	// The fish swims away without a hook set: a new fish follows after 1-3 s.
	f.event(biteReport(rod, fish, 1))
	next := waitPush(t, ch, 5*time.Second)
	if bytes.Equal(next.payload[29:45], fish) {
		t.Fatal("rearm reused the departed fish GUID")
	}
	f.mu.Lock()
	if n := len(f.rods[string(rod)].lost); n != 1 {
		t.Fatalf("lost history %d", n)
	}
	f.mu.Unlock()
	// A map change cancels pending timers.
	f.mu.Lock()
	f.rods[string(rod)].accepted = nil
	f.mu.Unlock()
	f.event(biteReport(rod, next.payload[29:45], 1))
	f.reset()
	select {
	case <-ch:
		t.Fatal("bite pushed after the map changed")
	case <-time.After(3500 * time.Millisecond):
	}
}

func TestThrowResponseListsRig(t *testing.T) {
	s := testService(t)
	rod := bytes.Repeat([]byte{1}, 16)
	hook := bytes.Repeat([]byte{2}, 16)
	line := bytes.Repeat([]byte{3}, 16)
	db := s.accounts.db
	user, err := s.accounts.register("thrower", "Thrower", "hash")
	if err != nil {
		t.Fatal(err)
	}
	for i, row := range []struct {
		g  []byte
		id string
	}{{rod, "spin_10001_S60L"}, {hook, "orig_20008_14"}, {line, "mono_15065"}} {
		if _, err := db.Exec("INSERT INTO inventory(userid,guid,item_id,bought_at) VALUES(?,?,?,?)", user, row.g, row.id, i+1); err != nil {
			t.Fatal(err)
		}
	}
	comps := `[[12,"` + hex.EncodeToString(hook) + `",1]]`
	extra := `{"line":"` + hex.EncodeToString(line) + `","reel":null}`
	if _, err := db.Exec("INSERT INTO rod_rigs(userid,rod_guid,rig_type,comps,extra,at) VALUES(?,?,1,?,?,1)", user, rod, comps, extra); err != nil {
		t.Fatal(err)
	}
	b, err := s.throwResponse(user, rod)
	if err != nil {
		t.Fatal(err)
	}
	// Baseline: 800 { null, "61"[hook 131, line 140, rod 157], null }.
	if !bytes.HasPrefix(b, append(object(800), 0, 3, 2, '6', '1', 3, 0)) || b[len(b)-1] != 0 {
		t.Fatalf("receipt header % x", b[:14])
	}
	at := 12
	for _, want := range []struct {
		tid  uint32
		guid []byte
	}{{131, hook}, {140, line}, {157, rod}} {
		if b[at] != 1 || le.Uint32(b[at+1:]) != want.tid {
			t.Fatalf("element at %d is type %d, want %d", at, le.Uint32(b[at+1:]), want.tid)
		}
		if !bytes.Contains(b[at:], want.guid) {
			t.Fatalf("type %d element lacks its GUID", want.tid)
		}
		rest := b[at+5:]
		end := len(b) - 1
		for _, tid := range []uint32{131, 140, 157} {
			marker := le.AppendUint32([]byte{1}, tid)
			if i := bytes.Index(rest, marker); tid != want.tid && i >= 0 && at+5+i < end {
				end = at + 5 + i
			}
		}
		at = end
	}
}

func TestBitePushMatchesBaseline(t *testing.T) {
	s := testService(t)
	raw, err := os.ReadFile("testdata/bite.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Rod, Hook string
		Cases     []struct {
			Place, Species, Fish, Payload string
			Seed                          uint64
			Kind, Tier                    int
			Weight                        int64
		}
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	tables, err := s.catalog.bites.load()
	if err != nil {
		t.Fatal(err)
	}
	economy, err := s.catalog.market.load()
	if err != nil {
		t.Fatal(err)
	}
	rod, _ := hex.DecodeString(ref.Rod)
	hook, _ := hex.DecodeString(ref.Hook)
	if len(ref.Cases) < 30 {
		t.Fatalf("only %d reference bites", len(ref.Cases))
	}
	for _, c := range ref.Cases {
		f, err := tables.pickFish(economy, s.accounts.db, 0, c.Place, newWeekRandom(c.Seed), nil, baitContext{}, nil)
		if err != nil || f == nil {
			t.Fatalf("%s/%d: no fish (%v)", c.Place, c.Seed, err)
		}
		if f.Species != c.Species || f.WeightG != c.Weight || f.CatchSize != c.Tier {
			t.Fatalf("%s/%d: drew %s %dg tier %d, baseline %s %dg tier %d", c.Place, c.Seed,
				f.Species, f.WeightG, f.CatchSize, c.Species, c.Weight, c.Tier)
		}
		fish, _ := hex.DecodeString(c.Fish)
		got, err := s.catalog.biteTemplate.rewrite(tables, rod, fish, hook, f, tables.rigFactor(c.Kind))
		if err != nil {
			t.Fatal(err)
		}
		want, _ := hex.DecodeString(c.Payload)
		if !bytes.Equal(got, want) {
			at := 0
			for at < min(len(got), len(want)) && got[at] == want[at] {
				at++
			}
			t.Fatalf("%s/%d %s: 14/14 differs at byte %d of %d/%d", c.Place, c.Seed, c.Species, at, len(got), len(want))
		}
	}
}

// rigAccount stores a float rod with a hook and line, as bought in a shop.
func rigAccount(t *testing.T, s *service, kind int) (int64, []byte, []byte) {
	t.Helper()
	rod := bytes.Repeat([]byte{1}, 16)
	hook := bytes.Repeat([]byte{2}, 16)
	line := bytes.Repeat([]byte{3}, 16)
	user, err := s.accounts.register(fmt.Sprintf("rig%d", kind), "Rig", "hash")
	if err != nil {
		t.Fatal(err)
	}
	for i, row := range []struct {
		g  []byte
		id string
	}{{rod, "spin_10001_S60L"}, {hook, "orig_20008_14"}, {line, "mono_15065"}} {
		if _, err := s.accounts.db.Exec("INSERT INTO inventory(userid,guid,item_id,bought_at) VALUES(?,?,?,?)", user, row.g, row.id, i+1); err != nil {
			t.Fatal(err)
		}
	}
	comps := `[[12,"` + hex.EncodeToString(hook) + `",1]]`
	extra := `{"line":"` + hex.EncodeToString(line) + `","reel":null}`
	if _, err := s.accounts.db.Exec("INSERT INTO rod_rigs(userid,rod_guid,rig_type,comps,extra,at) VALUES(?,?,?,?,?,1)", user, rod, kind, comps, extra); err != nil {
		t.Fatal(err)
	}
	return user, rod, hook
}

func capture(f *fishing) chan pushed {
	ch := make(chan pushed, 16)
	f.push = func(main, sub byte, payload []byte) error {
		ch <- pushed{main, sub, bytes.Clone(payload)}
		return nil
	}
	return ch
}

// reelReport builds 14/7: 03 00 0c <rod> 01 <u32 20> DTO20.
func reelReport(rod []byte, anim int32, depth, baitY float32) []byte {
	b := append([]byte{3, 0, 0x0c}, rod...)
	b = le.AppendUint32(append(b, 1), 20)
	b = le.AppendUint32(b, math.Float32bits(1))
	b = le.AppendUint32(b, math.Float32bits(baitY))
	b = le.AppendUint32(b, 0)
	b = append(b, 4, 'l', 'a', 'k', 'e')
	b = le.AppendUint32(b, 7)
	b = le.AppendUint32(b, uint32(anim))
	for range 4 {
		b = le.AppendUint32(b, 0)
	}
	b = le.AppendUint32(b, math.Float32bits(depth))
	return append(b, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
}

func fightReport(rod []byte, kg float32) []byte {
	b := append([]byte{3, 0, 0x0c}, rod...)
	b = le.AppendUint32(append(b, 1), 21)
	for _, v := range []float32{2, 2, kg} {
		b = le.AppendUint32(b, math.Float32bits(v))
	}
	return append(b, make([]byte, 60)...)
}

func TestReelStateFields(t *testing.T) {
	rod := bytes.Repeat([]byte{7}, 16)
	anim, depth, y, ok := reelState(reelReport(rod, 0x4800, 3.5, -2.25))
	if !ok || anim != 0x4800 || depth != 3.5 || y != -2.25 {
		t.Fatalf("parsed %x %v %v %v", anim, depth, y, ok)
	}
	if _, _, _, ok = reelState(reelReport(rod, 1, 1, 1)[:30]); ok {
		t.Fatal("truncated report accepted")
	}
}

func TestBottomBiteWaitsForSettle(t *testing.T) {
	s := testService(t)
	user, rod, _ := rigAccount(t, s, 12)
	f := newFishing(s, nil, user)
	f.unbaited = true // timer mechanics, not the bait plan
	ch := capture(f)
	f.mu.Lock()
	// The fall protection has passed; only the settle gate remains (12 s budget).
	f.rods[string(rod)] = &rodBite{inWater: true, castAt: time.Now().Add(-7 * time.Second), dist: 20, kind: 12}
	f.mu.Unlock()
	f.ready(append([]byte{2, 0, 0x0c}, rod...))
	select {
	case <-ch:
		t.Fatal("bottom bite before the bait settled")
	case <-time.After(1500 * time.Millisecond):
	}
	f.reel(reelReport(rod, 0x800, 4, -4))
	p := waitPush(t, ch, 2*time.Second)
	if !bytes.Equal(p.payload[8:24], rod) {
		t.Fatal("bite for another rod")
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if st := f.rods[string(rod)]; st.depth != 4 || st.baitDepth != 4 || !st.settledNow {
		t.Fatalf("14/7 state depth=%v bait=%v settled=%v", st.depth, st.baitDepth, st.settledNow)
	}
}

func TestFightLossRehooksNewFish(t *testing.T) {
	s := testService(t)
	user, rod, hook := rigAccount(t, s, 1)
	f := newFishing(s, nil, user)
	f.unbaited = true // timer mechanics, not the bait plan
	ch := capture(f)
	f.mu.Lock()
	f.rods[string(rod)] = &rodBite{inWater: true, castAt: time.Now().Add(-time.Minute), dist: 20, kind: 1}
	f.mu.Unlock()
	f.schedule(rod, rodGear{1, hook}, 0, scheduleOpts{})
	first := waitPush(t, ch, 2*time.Second).payload[29:45]
	f.event(biteReport(rod, first, 8))
	f.strike(append(append([]byte{4, 0, 0x0c}, rod...), append([]byte{0x0c}, first...)...))
	f.fight(fightReport(rod, 1.2))
	f.mu.Lock()
	if st := f.rods[string(rod)]; !st.fightHad || st.clicks != 1 || st.fightCount != 1 {
		t.Fatalf("fight evidence %v %d %d", st.fightHad, st.clicks, st.fightCount)
	}
	f.mu.Unlock()
	// The hooked weight drops to zero: the fish escaped and a new one is sent.
	f.fight(fightReport(rod, 0))
	next := waitPush(t, ch, 4*time.Second).payload[29:45]
	if bytes.Equal(next, first) {
		t.Fatal("re-hook reused the escaped fish")
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if st := f.rods[string(rod)]; st.rehookCount != 1 || st.clicks != 0 || st.fightHad {
		t.Fatalf("after re-hook count=%d clicks=%d fight=%v", st.rehookCount, st.clicks, st.fightHad)
	}
}

func TestStatusThreeResumesSameFish(t *testing.T) {
	s := testService(t)
	user, rod, hook := rigAccount(t, s, 1)
	f := newFishing(s, nil, user)
	f.unbaited = true // timer mechanics, not the bait plan
	ch := capture(f)
	var shift time.Duration
	var mu sync.Mutex
	f.now = func() time.Time { mu.Lock(); defer mu.Unlock(); return time.Now().Add(shift) }
	f.mu.Lock()
	f.rods[string(rod)] = &rodBite{inWater: true, castAt: time.Now().Add(-time.Minute), dist: 20, kind: 1}
	f.mu.Unlock()
	f.schedule(rod, rodGear{1, hook}, 0, scheduleOpts{})
	first := waitPush(t, ch, 2*time.Second)
	fish := first.payload[29:45]
	// Every attempt is refused with state 3 until the retries run out.
	for range biteAttempts - 1 {
		f.event(biteReport(rod, fish, 3))
		p := waitPush(t, ch, 3*time.Second)
		if !bytes.Equal(p.payload, first.payload) {
			t.Fatal("retry changed the fish")
		}
	}
	f.event(biteReport(rod, fish, 3))
	time.Sleep(time.Second)
	f.reel(reelReport(rod, 0, 2, -1))
	select {
	case <-ch:
		t.Fatal("resumed before its 6 s gap")
	case <-time.After(500 * time.Millisecond):
	}
	mu.Lock()
	shift = 7 * time.Second
	mu.Unlock()
	f.reel(reelReport(rod, 0, 2, -1))
	if p := waitPush(t, ch, 2*time.Second); !bytes.Equal(p.payload, first.payload) {
		t.Fatal("14/7 resume did not re-push the same fish")
	}
}
