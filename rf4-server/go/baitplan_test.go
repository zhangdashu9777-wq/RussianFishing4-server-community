package main

import (
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"
)

func TestBaitPlanMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/baitplan.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Now  int64
		Fish map[string]struct {
			Baits, Flavours, Lures []string
			Star                   string
		}
		Cases []struct {
			Place   string
			Seed    uint64
			Context struct {
				RigType int `json:"rig_type"`
				Mount   int
				Foods   []struct {
					ID             string
					Guid           string `json:"guid"`
					Hook           string `json:"hook_guid"`
					Slot, Cls, Arm int
					HookSlot       int `json:"hook_slot"`
				}
				Depth      *float64 `json:"depth_m"`
				BaitDepth  *float64 `json:"bait_depth_m"`
				Bobber     *float64 `json:"bobber_depth_m"`
				Animation  *int
				LureAnim   *int `json:"lure_animation"`
				SeaOK      bool `json:"sea_interface_ok"`
				NoActionOK bool `json:"no_action_ok"`
			}
			Result struct {
				Species        string
				Caught         int
				Penalty, Delay float64
				Star           bool
				WaitDepth      bool `json:"wait_depth"`
				WaitAction     bool `json:"wait_action"`
				Observe        bool
				Need           string
				Weights        [][2]any
			}
		}
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	data := &baitData{dir: filepath.Join("..", "data")}
	cat, err := data.load()
	if err != nil {
		t.Fatal(err)
	}
	now := time.Unix(ref.Now, 0)
	plan := cat.plan(now)
	if len(plan.fish) != len(ref.Fish) {
		t.Fatalf("plan has %d species, baseline %d", len(plan.fish), len(ref.Fish))
	}
	names := func(list []catNamed) []string {
		var out []string
		for _, b := range list {
			out = append(out, b.Name)
		}
		return out
	}
	for sid, want := range ref.Fish {
		f := plan.fish[sid]
		var lures []string
		for _, l := range f.lures {
			lures = append(lures, l.family)
		}
		if !slices.Equal(names(f.baits), want.Baits) || !slices.Equal(names(f.flavours), want.Flavours) ||
			!slices.Equal(lures, want.Lures) || f.star != want.Star {
			t.Fatalf("%s\n go %v %v %v %s\n py %v %v %v %s", sid, names(f.baits), names(f.flavours), lures, f.star,
				want.Baits, want.Flavours, want.Lures, want.Star)
		}
	}
	tables, err := readBiteTablesForTest()
	if err != nil {
		t.Fatal(err)
	}
	for n, c := range ref.Cases {
		ctx := baitContext{rigType: c.Context.RigType, mount: c.Context.Mount, main: -1,
			depth: c.Context.Depth, baitDepth: c.Context.BaitDepth, bobberDepth: c.Context.Bobber,
			anim: c.Context.Animation, lureAnim: c.Context.LureAnim, seaOK: c.Context.SeaOK, noActionOK: c.Context.NoActionOK}
		for i, f := range c.Context.Foods {
			guid, _ := hex.DecodeString(f.Guid)
			hook, _ := hex.DecodeString(f.Hook)
			ctx.foods = append(ctx.foods, baitFood{id: f.ID, guid: guid, hook: hook, slot: f.Slot, cls: f.Cls, arm: f.Arm, hookSlot: f.HookSlot})
			if f.Slot == 300 && ctx.main < 0 {
				ctx.main = i
			}
		}
		p := cat.pick(c.Place, ctx, tables.lure, now, newWeekRandom(c.Seed), nil)
		var weights [][2]any
		for _, w := range p.weights {
			weights = append(weights, [2]any{w.key, w.w})
		}
		r := c.Result
		got := fmt.Sprint(p.species, p.caught, p.penalty, p.delay, p.onStar, p.waitDepth, p.waitAction, p.observe, p.lureNeed, weights)
		want := fmt.Sprint(r.Species, r.Caught, r.Penalty, r.Delay, r.Star, r.WaitDepth, r.WaitAction, r.Observe, r.Need, r.Weights)
		if got != want {
			t.Fatalf("case %d %s rig %d\n go %s\n py %s", n, c.Place, ctx.rigType, got, want)
		}
	}
}

// The starter rod's context lists its bait and hook; on a sea map a
// freshwater rig gets no bite and no wait.
func TestBaitPlanBlocksFreshRigAtSea(t *testing.T) {
	s := testService(t)
	user, err := s.accounts.register("baitsea", "baitsea", "hash")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = s.accounts.db.Exec("INSERT INTO last_place(userid,place,at) VALUES(?,'level_012_north_sea',1) ON CONFLICT(userid) DO UPDATE SET place=excluded.place", user); err != nil {
		t.Fatal(err)
	}
	var rod []byte
	for _, item := range s.catalog.backpack.Starter["worm_01"] {
		if item.Rod != nil {
			rod = item.Raw[item.GUID : item.GUID+16]
			break
		}
	}
	ctx, err := s.baitContext(user, rod, baitEnv{})
	if err != nil || ctx.rigType == 0 || len(ctx.foods) == 0 || ctx.foods[0].hook == nil {
		t.Fatalf("context %+v %v", ctx, err)
	}
	pushes := make(chan pushed, 4)
	f := newFishing(s, nil, user)
	f.push = func(main, sub byte, payload []byte) error {
		pushes <- pushed{main, sub, payload}
		return nil
	}
	gear, err := s.rodGear(user, rod)
	if err != nil {
		t.Fatal(err)
	}
	f.rods[string(rod)] = &rodBite{inWater: true, castAt: time.Now().Add(-time.Minute), kind: gear.kind}
	f.schedule(rod, gear, 0, scheduleOpts{})
	select {
	case <-pushes:
		t.Fatal("a freshwater rig got a sea bite")
	case <-time.After(500 * time.Millisecond):
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if st := f.rods[string(rod)]; st.pick != nil || st.wait != nil {
		t.Fatalf("blocked cast kept %v / %v", st.pick, st.wait)
	}
}

func readBiteTablesForTest() (*biteTables, error) {
	return readBiteTables(filepath.Join("..", "data"))
}
