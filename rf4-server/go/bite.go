package main

import (
	"bytes"
	"crypto/rand"
	"database/sql"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"log"
	"math"
	"sync"
	"time"

	"github.com/google/uuid"
)

// Baseline timings and limits (handlers.py BITE_*, REHOOK_*), seconds unless named.
const (
	biteCastDelay      = 0.25
	bitePoleDelay      = 7.0
	biteAckWindow      = 0.8
	biteRetryGap       = 1.0
	biteAttempts       = 6
	biteFallProtect    = 6.0
	biteSettleTimeout  = 12.0
	biteSettleMask     = 0x800
	biteResumeRounds   = 6
	biteSilentAccept   = 2
	biteSilentMin      = 1.5
	biteSilentMax      = 3.0
	biteReject3Gap     = 6.0
	biteRebindMin      = 0.6
	biteRebindMax      = 1.2
	biteRebindMaxCount = 2
	biteRearmMin       = 1.0
	biteRearmMax       = 3.0
	biteLeftRepeat     = 3.0
	biteHoldTimeout    = 12.0
	rehookDelay        = 1.5
	rehookCooldownMin  = 2.0
	rehookCooldownMax  = 5.0
	rehookMaxPerCast   = 20
	fightWeightMinKg   = 0.001
	reelSpeedMin       = 0.05
	animTrolling       = 16384
	castDistMin        = 1.0
	castDistMax        = 120.0
	defaultPlace       = "level_001_lake"
)

// One rod's bite state, mirroring the baseline's per-rig dictionary. The
// landing fields arrive with the settlement step.
type rodBite struct {
	gen     int
	inWater bool
	castAt  time.Time
	dist    float64
	kind    int

	pick      *biteFish
	pickGen   int
	fish      *biteFish
	fishGUID  []byte
	pushFish  *biteFish
	pushGUID  []byte
	pushAt    time.Time
	pushing   bool
	pushed    []*biteFish
	lost      []*biteFish
	accepted  *biteFish
	silent    bool
	ack8At    time.Time
	acks      int
	ack3      int
	ack6      int
	retries3  int
	rejected  time.Time
	repushAt  time.Time
	lureMinAt time.Time
	waiting   bool
	waitCast  time.Time

	animMask   int
	recentMask int
	maskAt     time.Time
	settledNow bool
	settledAt  time.Time
	depth      float64
	baitDepth  float64
	baitKnown  bool
	// fresh: this cast has a 14/7 report. seaOK and noActionOK are the
	// cast's one draw for biting without a sea or lure action.
	fresh, seaOK, noActionOK bool
	wait                     *biteWait
	// Qualification facts: the last 14/7 animation mask and whether the
	// cast was from the shore (14/2 kojjcjhpejj false); nil is unknown.
	qualAnim  *int
	fromShore *bool
	// 17/9 overload window, snag and drag slip state of this cast.
	tensionSince, tensionLast, snagUntil, brakeSlipAt time.Time
	tensionCount, snagClicks, snagThreshold           int
	tensionFired                                      bool
	report                                            *tensionReport
	pullSecs                                          float64
	reelAt                                            time.Time

	clicks     int
	biteAt     time.Time
	fightCount int
	fightLast  time.Time
	fightState *[3]float64
	fightHad   bool

	rehookUntil   time.Time
	rehookCount   int
	rehookPending bool
	biteLost      bool
	resumeAt      time.Time
	resumeReason  string
	resumeRounds  int
	resumeSilent  int
	holdDeadline  time.Time
	rebindCount   int
}

// biteWait is a cast held by the bait plan until 14/7 reports the bait
// depth ("depth"), an action ("action", with the lure need) or a new sea
// layer or animation ("observe", keyed by the last state).
type biteWait struct{ kind, need, last string }

type fishing struct {
	s    *service
	rt   *rtConn
	user int64
	push func(main, sub byte, payload []byte) error
	now  func() time.Time

	mu   sync.Mutex
	rods map[string]*rodBite
	held string
	rng  *weekRandom
	// unbaited draws from the map's configured weights without the bait
	// plan; only timer tests on rigs without baits set it.
	unbaited bool
}

func newFishing(s *service, rt *rtConn, user int64) *fishing {
	var seed [8]byte
	_, _ = rand.Read(seed[:])
	f := &fishing{s: s, rt: rt, user: user, now: time.Now, rods: map[string]*rodBite{},
		rng: newWeekRandom(binary.LittleEndian.Uint64(seed[:]))}
	if rt != nil {
		f.push = rt.push
	}
	return f
}

func (f *fishing) done() <-chan struct{} {
	if f.rt == nil {
		return nil
	}
	return f.rt.done
}

// sleep returns false when the connection ended first.
func (f *fishing) sleep(seconds float64) bool {
	if seconds <= 0 {
		return true
	}
	t := time.NewTimer(time.Duration(seconds * float64(time.Second)))
	defer t.Stop()
	select {
	case <-t.C:
		return true
	case <-f.done():
		return false
	}
}

func (f *fishing) after(seconds float64) time.Time {
	return f.now().Add(time.Duration(seconds * float64(time.Second)))
}

func (f *fishing) rod(guid []byte) *rodBite {
	st := f.rods[string(guid)]
	if st == nil {
		st = &rodBite{dist: math.NaN()}
		f.rods[string(guid)] = st
	}
	return st
}

// Map changes and scene re-entry invalidate every pending bite of the account.
func (f *fishing) reset() {
	f.mu.Lock()
	defer f.mu.Unlock()
	for key, st := range f.rods {
		st.gen++
		st.inWater = false
		delete(f.rods, key)
	}
}

// call handles the fishing reports. Everything except the 14/2 receipt is
// acknowledged without a response, as in the baseline.
func (f *fishing) call(sub byte, args []byte, now time.Time) ([]byte, bool, error) {
	switch sub {
	case 2:
		b, err := f.cast(args, now)
		return b, false, err
	case 4:
		b, err := f.land(args)
		return b, false, err
	case 3:
		f.ready(args)
	case 7:
		f.reel(args)
	case 8:
		f.fight(args)
	case 9:
		f.lift(args)
	case 11:
		f.strike(args)
	case 12:
		f.event(args)
	default:
		return nil, false, errors.New("未知钓鱼请求。")
	}
	return nil, true, nil
}

// firstRod is the leading 0c <rod> argument shared by every 14/x report.
func firstRod(args []byte) []byte {
	if len(args) >= 19 && args[2] == 0x0c {
		return args[3:19]
	}
	return nil
}

// castDistance reads DTO19's first float after "03 00 0c <rod> 01 <u32 19>".
func castDistance(args []byte) float64 {
	if len(args) < 32 || !bytes.Equal(args[:3], []byte{3, 0, 0x0c}) || !bytes.Equal(args[19:24], []byte{1, 19, 0, 0, 0}) {
		return math.NaN()
	}
	d := float64(math.Float32frombits(le.Uint32(args[24:])))
	if math.IsNaN(d) || math.IsInf(d, 0) || d < castDistMin || d > castDistMax {
		return math.NaN()
	}
	return d
}

// castFromShore reads DTO19 kojjcjhpejj (true on a boat) after the three
// floats, the str8 and the Int32; nil when the state is absent.
func castFromShore(args []byte) *bool {
	if len(args) < 37 || !bytes.Equal(args[:3], []byte{3, 0, 0x0c}) || !bytes.Equal(args[19:24], []byte{1, 19, 0, 0, 0}) {
		return nil
	}
	p := 36 + 1
	if n := args[36]; n != 0xff {
		p += int(n)
	}
	p += 4
	if p >= len(args) {
		return nil
	}
	shore := args[p] == 0
	return &shore
}

type rodGear struct {
	kind int
	hook []byte
}

func (s *service) rodGear(user int64, rod []byte) (rodGear, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return rodGear{}, err
	}
	defer tx.Rollback()
	rules := s.catalog.castRules()
	r := castReader{tx, user, &rules, s.accounts.classes}
	item, err := r.item(rod)
	if err != nil {
		return rodGear{}, err
	}
	rig, err := r.rig(rod, item)
	if err != nil {
		return rodGear{}, err
	}
	hook, err := r.hook(rig)
	if err != nil {
		return rodGear{}, err
	}
	return rodGear{rig.kind, hook}, tx.Commit()
}

func (f *fishing) cast(args []byte, now time.Time) ([]byte, error) {
	var rod []byte
	if len(args) >= 20 && args[0] == 3 && args[2] == 0x0c {
		rod = bytes.Clone(args[3:19])
	}
	if rod == nil {
		return nil, errors.New("抛竿请求缺少鱼竿。")
	}
	gear, err := f.s.rodGear(f.user, rod)
	if err != nil {
		return nil, errors.New("抛竿失败，请检查钓组存档。")
	}
	// A premium cast starts today's Happy Hour.
	if err := f.s.activateHappyHour(f.user, now); err != nil {
		log.Printf("欢乐时光激活失败 userid=%d: %v", f.user, err)
	}
	dist := castDistance(args)
	counted := dist
	if math.IsNaN(counted) {
		counted = 0
	}
	logActivity(f.s.recordCast(f.user, rod, counted), "抛竿统计", f.user)
	f.mu.Lock()
	st := f.rod(rod)
	// A new cast keeps the last water depth: 14/14 can precede the first 14/7.
	*st = rodBite{gen: st.gen + 1, inWater: true, castAt: now, dist: dist, kind: gear.kind,
		depth: st.depth, baitDepth: st.baitDepth, baitKnown: st.baitKnown, qualAnim: st.qualAnim, fromShore: castFromShore(args)}
	delay := bitePoleDelay
	if tables, err := f.s.catalog.bites.load(); err == nil {
		roll := f.rng.uniform()
		st.seaOK, st.noActionOK = roll < seaNoActionChance, roll < tables.lure.noState
		if rigStyle(gear.kind) == styleLure && gear.kind > 0 {
			delay = pyUniform(f.rng, tables.lure.minDelay[0], tables.lure.minDelay[1])
			st.lureMinAt = now.Add(time.Duration(delay * float64(time.Second)))
		}
	}
	f.mu.Unlock()
	payload, err := f.s.throwResponse(f.user, rod)
	if err != nil {
		return nil, errors.New("抛竿失败，请检查钓组存档。")
	}
	f.schedule(rod, gear, delay, scheduleOpts{waitBottom: true})
	return payload, nil
}

// throwResponse is the 800 receipt listing the cast rig: parts, line, reel
// and finally the rod itself, each as the account's inventory element.
func (s *service) throwResponse(user int64, rod []byte) ([]byte, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	rules := s.catalog.castRules()
	r := castReader{tx, user, &rules, s.accounts.classes}
	item, err := r.item(rod)
	if err != nil {
		return nil, err
	}
	rig, err := r.rig(rod, item)
	if err != nil {
		return nil, err
	}
	var order [][]byte
	for _, c := range rig.comps {
		order = append(order, c.id)
	}
	for _, g := range [][]byte{rig.line, rig.reel, rod} {
		if g != nil {
			order = append(order, g)
		}
	}
	all, err := s.backpackItems(tx, user)
	if err != nil {
		return nil, err
	}
	index := packIndex(all)
	rods, err := savedRods(tx, user, false)
	if err != nil {
		return nil, err
	}
	parents := rigParents(rods)
	seen := map[string]bool{}
	var elements [][]byte
	for _, g := range order {
		i, ok := index[string(g)]
		if !ok || i.tpl == nil || seen[i.guid] {
			continue
		}
		seen[i.guid] = true
		el, err := s.inventoryElement(tx, user, i, nil, false)
		if err != nil {
			return nil, err
		}
		elements = append(elements, rigParentElement(el, i, parents[i.guid], rods, false))
	}
	if err = tx.Commit(); err != nil {
		return nil, err
	}
	if len(elements) == 0 {
		return append(object(800), 0, 0, 0), nil
	}
	push := itemsPush(elements)
	reply := append(object(800), 0)
	reply = append(reply, push.payload[:len(push.payload)-1]...)
	return append(reply, 0), nil
}

func (s *service) currentPlace(user int64) string {
	var place string
	err := s.accounts.db.QueryRow("SELECT place FROM last_place WHERE userid=?", user).Scan(&place)
	if err != nil || place == "" {
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			log.Printf("读取当前地图失败: %v", err)
		}
		return defaultPlace
	}
	return place
}

type scheduleOpts struct {
	reuse      *biteFish // re-push this rod's existing fish instead of drawing
	waitBottom bool      // bottom casts wait for the 14/7 settle bit first
	validate   bool      // a replacement after a confirmed loss rechecks the hook
}

// schedule mirrors _schedule_bite: draw once per cast (or reuse the rod's
// fish), apply the style delays, then push 14/14 from a timer.
func (f *fishing) schedule(rod []byte, gear rodGear, delay float64, o scheduleOpts) {
	tables, err := f.s.catalog.bites.load()
	if err != nil {
		log.Printf("读取发鱼配置失败: %v", err)
		return
	}
	style := ""
	if gear.kind > 0 {
		style = rigStyle(gear.kind)
	}
	f.mu.Lock()
	st := f.rods[string(rod)]
	if st == nil || !st.inWater {
		f.mu.Unlock()
		return
	}
	if o.reuse != nil {
		if !bytes.Equal(o.reuse.GUID, st.fishGUID) || !st.ack8At.IsZero() || st.accepted != nil {
			f.mu.Unlock()
			return
		}
	} else if st.accepted != nil || st.pushFish != nil {
		f.mu.Unlock()
		return
	}
	if o.waitBottom && o.reuse == nil && style == styleBottom {
		if st.waiting && st.waitCast.Equal(st.castAt) {
			f.mu.Unlock()
			return
		}
		st.waiting, st.waitCast = true, st.castAt
		f.mu.Unlock()
		go f.awaitBottom(rod, st, gear)
		return
	}
	fish := o.reuse
	var ctx baitContext
	var bonus *skillBonus
	if fish == nil && !f.unbaited && (st.pick == nil || st.pickGen != st.gen) {
		// Read the rig outside the lock; the cast may move on meanwhile.
		env, gen := f.env(st, tables.lure.memory), st.gen
		f.mu.Unlock()
		ctx, err = f.s.baitContext(f.user, rod, env)
		if err == nil {
			// A failed skill read only drops the bonus.
			if bonus, err = f.s.rigSkillBonus(f.user, rod); err != nil {
				log.Printf("读取钓具技能加成失败，按无加成: %v", err)
				bonus, err = nil, nil
			}
		}
		f.mu.Lock()
		if err != nil || f.rods[string(rod)] != st || st.gen != gen || !st.inWater || st.accepted != nil || st.pushFish != nil {
			f.mu.Unlock()
			if err != nil {
				log.Printf("读取钓组饵料失败: %v", err)
			}
			return
		}
	}
	if fish == nil {
		if fish = st.pick; fish == nil || st.pickGen != st.gen {
			place := f.s.currentPlace(f.user)
			economy, err := f.s.catalog.market.load()
			if err != nil {
				f.mu.Unlock()
				log.Printf("地图 %s 本次不发鱼: %v", place, err)
				return
			}
			var policy *baitPolicy
			if !f.unbaited {
				cat, err := f.s.catalog.baits.load()
				if err != nil {
					f.mu.Unlock()
					log.Printf("鱼饵目录不可用，本次不发鱼: %v", err)
					return
				}
				var transform func([]weighted) []weighted
				if bonus != nil && bonus.rareWeight > 1 {
					transform = func(w []weighted) []weighted { return tables.boostRare(economy, place, w, bonus.rareWeight) }
				}
				policy = cat.pick(place, ctx, tables.lure, f.now(), f.rng, transform)
			}
			if policy != nil && policy.species == "" {
				st.pick = nil
				switch {
				case policy.waitDepth:
					st.wait = &biteWait{kind: "depth"}
				case policy.waitAction:
					st.wait = &biteWait{kind: "action", need: policy.lureNeed}
				case policy.observe:
					st.wait = &biteWait{kind: "observe", last: ctx.stateKey()}
				}
				f.mu.Unlock()
				log.Printf("鱼口限制（竿 %s）：%s", hex.EncodeToString(rod[:4]), policy.reason)
				return
			}
			fish, err = tables.pickFish(economy, f.s.accounts.db, f.user, place, f.rng, policy, ctx, bonus)
			if err != nil || fish == nil {
				f.mu.Unlock()
				log.Printf("地图 %s 本次不发鱼: %v", place, err)
				return
			}
			if policy != nil {
				fish.Equipment, fish.BaitDelay = ctx.fingerprint(), policy.delay
				if policy.caught >= 0 {
					food := ctx.foods[policy.caught]
					fish.BaitHook, fish.BiteArm, fish.BiteSlot = food.hook, &food.arm, food.slot
				}
			}
			st.pick, st.pickGen = fish, st.gen
		}
		now := f.now()
		if t := st.lureMinAt.Sub(now).Seconds(); t > delay {
			delay = t
		}
		if style == styleFloat || style == styleBottom {
			if t := st.castAt.Add(biteFallProtect * time.Second).Sub(now).Seconds(); t > delay {
				delay = t
			}
		}
		recent := st.recentMask | st.animMask
		switch {
		case style == styleLure && recent&animTrolling != 0:
			wait := pyUniform(f.rng, tables.lure.trolling[0], tables.lure.trolling[1])
			delay = max(delay, wait)
		case style == styleLure:
			delay = max(delay, tables.lure.distanceDelay(st.dist))
		case style == styleSea && !tables.lure.fast[fish.Species]:
			delay = max(delay, pyUniform(f.rng, tables.lure.sea[0], tables.lure.sea[1]))
		}
		if !(style == styleSea && tables.lure.fast[fish.Species]) {
			delay = max(delay, fish.BaitDelay) // a species on its own star bait
		}
		hook := gear.hook
		if fish.BaitHook != nil {
			hook = fish.BaitHook // the hook of the bait the fish took
		}
		guid := uuid.New()
		payload, err := f.s.catalog.biteTemplate.rewrite(tables, rod, guid[:], hook, fish, tables.rigFactor(gear.kind))
		if err != nil {
			st.pick = nil
			f.mu.Unlock()
			log.Printf("14/14 编码失败，取消本次发鱼: %v", err)
			return
		}
		cfg := *fish
		cfg.GUID, cfg.Payload = guid[:], payload
		fish = &cfg
		st.fish, st.fishGUID = fish, fish.GUID
	}
	st.gen++
	gen := st.gen
	if o.validate {
		st.rehookPending = true
	}
	f.mu.Unlock()
	go f.fire(rod, st, gen, fish, delay, o)
}

// awaitBottom holds a bottom cast until 14/7 reports the bait at rest, or the
// timeout passes, then draws and pushes.
func (f *fishing) awaitBottom(rod []byte, st *rodBite, gear rodGear) {
	f.mu.Lock()
	castAt := st.castAt
	f.mu.Unlock()
	deadline := castAt.Add(biteSettleTimeout * time.Second)
	for {
		f.mu.Lock()
		cur := f.rods[string(rod)] == st && st.waiting && st.waitCast.Equal(castAt)
		if !cur || !st.inWater {
			if cur {
				st.waiting = false
			}
			f.mu.Unlock()
			return
		}
		settled := st.settledNow
		if settled || !f.now().Before(deadline) {
			st.waiting = false
			f.mu.Unlock()
			f.schedule(rod, gear, biteCastDelay, scheduleOpts{})
			return
		}
		f.mu.Unlock()
		if !f.sleep(0.2) {
			return
		}
	}
}

func (f *fishing) fire(rod []byte, st *rodBite, gen int, fish *biteFish, delay float64, o scheduleOpts) {
	if !f.sleep(delay) {
		return
	}
	f.mu.Lock()
	st.pushing = true
	f.mu.Unlock()
	defer func() {
		f.mu.Lock()
		st.pushing = false
		f.mu.Unlock()
	}()
	alive := func() bool { return f.rods[string(rod)] == st && st.gen == gen && st.inWater }
	if o.validate {
		gear, err := f.s.rodGear(f.user, rod)
		f.mu.Lock()
		if !alive() {
			f.mu.Unlock()
			return
		}
		st.rehookPending = false
		if err != nil || gear.hook == nil {
			f.endCast(st)
			f.mu.Unlock()
			log.Printf("补鱼取消：钓组缺钩，竿=%s", hex.EncodeToString(rod[:4]))
			return
		}
		f.mu.Unlock()
	}
	for attempt := 1; attempt <= biteAttempts; attempt++ {
		if fish.Equipment != "" {
			// The fish took a bait of the rig as drawn; a changed bait or rig
			// cancels it (a replacement after a loss draws again).
			f.mu.Lock()
			env := f.env(st, 0)
			f.mu.Unlock()
			if ctx, err := f.s.baitContext(f.user, rod, env); err == nil && ctx.fingerprint() != fish.Equipment {
				f.mu.Lock()
				if !alive() || st.accepted != nil || st.pushFish != nil {
					f.mu.Unlock()
					return
				}
				st.gen++
				st.fish, st.fishGUID, st.pick, st.rehookPending = nil, nil, nil, false
				retry := o.validate && st.inWater
				f.mu.Unlock()
				log.Printf("14/14 推送前饵或钓组已变，作废这条鱼（竿 %s）", hex.EncodeToString(rod[:4]))
				if retry {
					if gear, err := f.s.rodGear(f.user, rod); err == nil {
						f.schedule(rod, gear, 2.0, scheduleOpts{validate: true})
					}
				}
				return
			}
		}
		f.mu.Lock()
		if !alive() || st.accepted != nil {
			f.mu.Unlock()
			return
		}
		seen, seen3, seen6 := st.acks, st.ack3, st.ack6
		st.pushAt, st.pushFish, st.pushGUID = f.now(), fish, fish.GUID
		if n := len(st.pushed); n == 0 || st.pushed[n-1] != fish {
			st.pushed = append(st.pushed, fish)
		}
		f.mu.Unlock()
		if err := f.push(14, 14, fish.Payload); err != nil {
			f.mu.Lock()
			if st.pushFish == fish {
				st.pushFish, st.pushGUID, st.pushAt = nil, nil, time.Time{}
			}
			f.mu.Unlock()
			return
		}
		log.Printf("14/14 推送第 %d/%d 次 竿=%s %s %dg", attempt, biteAttempts, hex.EncodeToString(rod[:4]), fish.Species, fish.WeightG)
		got := false
		for waited := 0.0; waited < biteAckWindow; waited += 0.05 {
			if !f.sleep(0.05) {
				return
			}
			f.mu.Lock()
			got = st.acks != seen
			stop := !alive() || st.accepted != nil || st.fightCount > 0
			f.mu.Unlock()
			if got || stop {
				break
			}
		}
		f.mu.Lock()
		if !alive() || st.accepted != nil || st.fightCount > 0 {
			f.mu.Unlock()
			return
		}
		if !got {
			// No receipt. Unless a bottom rig is still sinking, keep the
			// identity as silently accepted so a landing can settle it.
			settled := !st.settledAt.Before(st.castAt.Add(-500 * time.Millisecond))
			if st.kind == 0 || rigStyle(st.kind) != styleBottom || settled {
				st.accepted, st.silent, st.resumeAt = fish, true, time.Time{}
				f.armHold(st)
			} else {
				st.resumeSilent++
				st.accepted, st.silent = fish, true
				if st.resumeSilent >= biteSilentAccept {
					st.resumeAt = time.Time{}
				} else {
					f.armResume(st, "silent", biteSilentMin, biteSilentMax)
				}
			}
			f.mu.Unlock()
			return
		}
		if st.ack6 != seen6 {
			if st.pushFish != nil {
				st.accepted, st.silent = st.pushFish, false
			}
			st.resumeAt = time.Time{}
			f.mu.Unlock()
			return
		}
		if st.ack3 != seen3 {
			if attempt < biteAttempts {
				f.mu.Unlock()
				if !f.sleep(biteRetryGap) {
					return
				}
				continue
			}
			f.armResume(st, "status3", biteReject3Gap, biteReject3Gap)
		}
		f.mu.Unlock()
		return
	}
}

// armResume registers a 14/7-driven re-push of the same fish. Caller holds mu.
func (f *fishing) armResume(st *rodBite, reason string, lo, hi float64) {
	if st.resumeRounds >= biteResumeRounds {
		return
	}
	st.resumeRounds++
	st.resumeAt = f.after(pyUniform(f.rng, lo, hi))
	st.resumeReason = reason
}

func (f *fishing) armHold(st *rodBite) { st.holdDeadline = f.after(biteHoldTimeout) }

// forget cancels the rod's current fish while keeping the cast. Caller holds mu.
func (f *fishing) forget(st *rodBite) {
	keep := rodBite{gen: st.gen + 1, inWater: st.inWater, castAt: st.castAt, dist: st.dist, kind: st.kind,
		pick: st.pick, pickGen: st.pickGen, lost: st.lost, lureMinAt: st.lureMinAt, recentMask: st.recentMask,
		maskAt: st.maskAt, settledNow: st.settledNow, depth: st.depth, baitDepth: st.baitDepth, qualAnim: st.qualAnim, fromShore: st.fromShore,
		rehookUntil: st.rehookUntil, rehookCount: st.rehookCount, acks: st.acks, ack3: st.ack3, ack6: st.ack6,
		biteLost: true}
	*st = keep
}

// endCast stops a cast whose rig can no longer hold a fish. Caller holds mu.
func (f *fishing) endCast(st *rodBite) {
	*st = rodBite{gen: st.gen + 1, dist: math.NaN(), lost: st.lost}
}

func biteEvent(args []byte) (rod, fish []byte, state int) {
	state = -1
	if len(args) >= 37 && args[0] == 3 && args[2] == 0x0c && args[19] == 0x0c {
		rod, fish = args[3:19], args[20:36]
	}
	if i := bytes.Index(args, []byte{1, 0x18, 0, 0, 0}); i >= 0 && i+6 <= len(args) {
		state = int(args[i+5])
	}
	return
}

// event handles 14/12, the client's verdict on a pushed fish.
func (f *fishing) event(args []byte) {
	rod, fish, state := biteEvent(args)
	f.mu.Lock()
	defer f.mu.Unlock()
	st := f.rods[string(rod)]
	if st == nil || rod == nil || !st.inWater || !bytes.Equal(fish, st.fishGUID) || !bytes.Equal(fish, st.pushGUID) {
		return
	}
	switch state {
	case 6: // the fish is in the rig waiting for the strike
		st.acks++
		st.ack6++
		st.rejected = f.now()
		if st.pushFish != nil {
			st.accepted, st.silent = st.pushFish, false
		}
		if st.ack8At.IsZero() {
			st.ack8At = f.now()
		}
		st.resumeAt = time.Time{}
		f.armHold(st)
	case 3: // not yet waiting for a bite: retry the same fish later
		st.acks++
		st.ack3++
		st.rejected = f.now()
		if st.accepted != nil && st.accepted == st.pushFish {
			st.accepted, st.silent = nil, false
		}
		st.ack8At, st.holdDeadline = time.Time{}, time.Time{}
		st.retries3++
		if st.retries3 <= 2 {
			f.armResume(st, "status3", biteReject3Gap, biteReject3Gap)
		} else {
			st.resumeAt = time.Time{}
		}
	case 8:
		if st.ack8At.IsZero() {
			st.acks++
			st.ack8At = f.now()
			st.rebindCount = 0
			f.armHold(st)
			if st.pushFish != nil {
				st.accepted, st.silent = st.pushFish, false
				if st.resumeReason == "rebind" {
					st.resumeAt = time.Time{}
				}
			}
			return
		}
		// A later 8 on the departure path: the fish left without a strike.
		if f.now().Sub(st.ack8At).Seconds() >= biteLeftRepeat && st.clicks == 0 && st.fightCount == 0 && st.ack6 == 0 {
			f.fishLeft(rod, st)
		}
	case 1, 2, 5, 7:
		f.fishLeft(rod, st)
	}
}

// fishLeft: with hook-set or fight evidence the fish escaped and is
// replaced; otherwise it only inspected the bait, so it is kept in the
// history and the next bite is quietly scheduled. Caller holds mu.
func (f *fishing) fishLeft(rod []byte, st *rodBite) {
	if !st.inWater {
		return
	}
	if st.clicks > 0 || st.fightCount > 0 || st.fightHad {
		f.rehook(rod, st, nil, true)
		return
	}
	pushed := st.pushed
	if lost := st.pushFish; lost != nil {
		if len(pushed) == 0 || pushed[len(pushed)-1] != lost {
			pushed = append(pushed, lost)
		}
		st.lost = append(st.lost, lost)
		if len(st.lost) > 8 {
			st.lost = st.lost[len(st.lost)-8:]
		}
	}
	f.forget(st)
	st.pushed = pushed
	st.biteLost = false
	if st.rehookPending {
		return
	}
	delay := pyUniform(f.rng, biteRearmMin, biteRearmMax)
	go func() {
		if gear, err := f.s.rodGear(f.user, rod); err == nil {
			f.schedule(rod, gear, delay, scheduleOpts{})
		}
	}()
}

// rehook replaces a fish lost after the strike, with a cooldown and a
// per-cast cap. Caller holds mu.
func (f *fishing) rehook(rod []byte, st *rodBite, snap *[3]float64, confirmed bool) bool {
	if st.rehookPending || !st.inWater {
		return false
	}
	if snap != nil {
		if snap[2] >= fightWeightMinKg {
			st.fightHad = true
			return false
		}
		if !st.fightHad {
			return false
		}
		confirmed = true
	}
	if confirmed {
		// An accepted fish that got away before landing counts as escaped.
		if fish := bytes.Clone(st.fishGUID); st.accepted != nil || st.fightHad {
			go func() { logActivity(f.s.recordEscape(f.user, fish), "逃鱼统计", f.user) }()
		}
		f.forget(st)
	} else if st.clicks > 0 || st.accepted != nil {
		return false
	}
	now := f.now()
	if st.rehookUntil.After(now) && !confirmed {
		return false
	}
	if st.rehookCount >= rehookMaxPerCast {
		log.Printf("竿 %s 脱钩补鱼已达本杆上限 %d 次", hex.EncodeToString(rod[:4]), rehookMaxPerCast)
		return false
	}
	delay := max(rehookDelay, st.rehookUntil.Sub(now).Seconds())
	cooldown := pyUniform(f.rng, rehookCooldownMin, rehookCooldownMax)
	extra := 0.0
	if confirmed {
		extra = delay
	}
	st.rehookUntil = now.Add(time.Duration((cooldown + extra) * float64(time.Second)))
	st.rehookCount++
	if !confirmed {
		f.forget(st)
	}
	st.rehookPending = true
	go func() {
		gear, err := f.s.rodGear(f.user, rod)
		f.mu.Lock()
		st.rehookPending = false
		f.mu.Unlock()
		if err == nil {
			f.schedule(rod, gear, delay, scheduleOpts{validate: confirmed})
		}
	}()
	return true
}

// ready handles 14/3, the rod settling after the cast animation.
func (f *fishing) ready(args []byte) {
	rod := firstRod(args)
	f.mu.Lock()
	st := f.rods[string(rod)]
	if st == nil || !st.inWater {
		f.mu.Unlock()
		return
	}
	busy := st.rehookPending || st.biteLost || st.accepted != nil || st.pushFish != nil && !st.pushAt.IsZero() ||
		st.fightCount > 0 || st.fightState != nil
	if busy {
		// A fallback push rejected before the bait landed is retried with the same fish.
		retry := !st.pushAt.IsZero() && !st.rejected.Before(st.pushAt) && st.accepted == nil &&
			st.ack8At.IsZero() && st.fightCount == 0 && st.fightState == nil
		f.mu.Unlock()
		if retry {
			f.repush(rod, biteCastDelay, false)
		}
		return
	}
	*st = rodBite{gen: st.gen, inWater: true, castAt: st.castAt, dist: st.dist, kind: st.kind,
		lureMinAt: st.lureMinAt, depth: st.depth, baitDepth: st.baitDepth, recentMask: st.recentMask, qualAnim: st.qualAnim, fromShore: st.fromShore,
		maskAt: st.maskAt, settledNow: st.settledNow, waiting: st.waiting, waitCast: st.waitCast,
		acks: st.acks, ack3: st.ack3, ack6: st.ack6, lost: st.lost}
	rod = bytes.Clone(rod)
	f.mu.Unlock()
	gear, err := f.s.rodGear(f.user, rod)
	if err == nil {
		f.schedule(rod, gear, biteCastDelay, scheduleOpts{waitBottom: true})
	}
}

// reelState reads DTO20 up to halihhfpmih: animation mask, water depth and
// the rig's world y.
func reelState(args []byte) (anim int, depth, baitY float64, ok bool) {
	if len(args) < 24 || args[0] < 2 || args[2] != 0x0c || args[19] != 1 || le.Uint32(args[20:]) != 20 {
		return
	}
	b := args[24:]
	if len(b) < 13 {
		return
	}
	baitY = float64(math.Float32frombits(le.Uint32(b[4:])))
	p := 12
	if n := int(b[p]); n != 0xff {
		p += n
	}
	p++
	if p+4+4+16+4 > len(b) {
		return
	}
	anim = int(int32(le.Uint32(b[p+4:])))
	depth = float64(math.Float32frombits(le.Uint32(b[p+24:])))
	return anim, depth, baitY, true
}

// reel handles 14/7 (about once a second): settle and lure state, water
// depth, and the resume and hold timers.
func (f *fishing) reel(args []byte) {
	rod := bytes.Clone(firstRod(args))
	anim, depth, baitY, ok := reelState(args)
	f.mu.Lock()
	st := f.rods[string(rod)]
	if st == nil {
		f.mu.Unlock()
		return
	}
	now := f.now()
	memory := 5.0
	if tables, err := f.s.catalog.bites.load(); err == nil {
		memory = tables.lure.memory
	}
	if ok {
		st.animMask = anim
		st.qualAnim = &anim
		st.settledNow = anim&biteSettleMask != 0
		if st.settledNow && st.inWater {
			st.settledAt = now
		}
		if !st.maskAt.IsZero() && now.Sub(st.maskAt).Seconds() > memory {
			st.recentMask = 0
		}
		if anim != 0 {
			st.recentMask |= anim
			st.maskAt = now
		}
		if depth > 0 && !math.IsInf(depth, 0) {
			st.depth = depth
		}
		if !math.IsNaN(baitY) && !math.IsInf(baitY, 0) {
			st.baitDepth, st.baitKnown = max(0, -baitY), true
		}
		st.fresh = true
	}
	// A cast held by the bait plan is judged again once 14/7 brings what
	// it waited for.
	var waited *biteWait
	var observe *baitEnv
	retryDelay := 0.0
	if w := st.wait; w != nil && st.inWater && st.pushFish == nil && st.accepted == nil {
		ready := false
		switch w.kind {
		case "depth":
			ready = st.baitKnown && st.baitDepth >= seaMinFishDepth
		case "observe":
			if st.baitKnown && st.baitDepth >= seaMinFishDepth {
				env := f.env(st, memory)
				observe = &env
			}
		default:
			if w.need != "" {
				mask := st.recentMask
				if st.maskAt.IsZero() || now.Sub(st.maskAt).Seconds() > memory {
					mask = 0
				}
				ready = lureStateOK(w.need, mask)
			} else {
				ready = st.qualAnim != nil && *st.qualAnim&animSeaAction != 0
			}
		}
		if ready || observe != nil {
			waited = w
			retryDelay = max(0.3, st.lureMinAt.Sub(now).Seconds())
		}
		if ready {
			st.wait = nil
		}
	}
	resume := f.dueResume(st)
	f.dueHold(rod, st)
	reeling := 0.0
	if ok && depth >= reelSpeedMin {
		dt := 1.0
		if !st.reelAt.IsZero() {
			dt = max(0.2, min(5, now.Sub(st.reelAt).Seconds()))
		}
		st.reelAt = now
		st.pullSecs += dt
		reeling = dt
	} else {
		st.reelAt = time.Time{}
	}
	f.mu.Unlock()
	if reeling > 0 {
		// Reeling costs extra energy: 1.2 m/s counts once, fast reeling up to twice.
		logActivity(f.s.spendReeling(f.user, reeling, min(depth/1.2, 2.0), now), "收线体力消耗", f.user)
	}
	if resume != nil {
		if gear, err := f.s.rodGear(f.user, rod); err == nil {
			f.schedule(rod, gear, biteCastDelay, scheduleOpts{reuse: resume})
		}
	}
	if waited == nil {
		return
	}
	if observe != nil {
		// A sea cast without fish: re-judge only when the bait layer, the
		// animation or the rig changed.
		ctx, err := f.s.baitContext(f.user, rod, *observe)
		if err != nil {
			return
		}
		key := ctx.stateKey()
		f.mu.Lock()
		changed := st.wait == waited && key != waited.last
		if changed {
			waited.last = key
			st.wait = nil
		}
		f.mu.Unlock()
		if !changed {
			return
		}
	}
	if gear, err := f.s.rodGear(f.user, rod); err == nil {
		f.schedule(rod, gear, retryDelay, scheduleOpts{})
	}
}

// dueResume returns the fish to re-push when a silent/status-3/rebind resume
// has come due. Caller holds mu.
func (f *fishing) dueResume(st *rodBite) *biteFish {
	if st.resumeAt.IsZero() {
		return nil
	}
	if !st.inWater || st.clicks > 0 || st.fightCount > 0 {
		st.resumeAt = time.Time{}
		return nil
	}
	rebind := st.resumeReason == "rebind"
	if st.accepted != nil && !st.silent && !rebind {
		st.resumeAt = time.Time{}
		return nil
	}
	if st.pushing || f.now().Before(st.resumeAt) {
		return nil
	}
	fish := st.fish
	if fish == nil {
		fish = st.pushFish
	}
	if fish == nil {
		fish = st.accepted
	}
	st.resumeAt = time.Time{}
	if fish == nil {
		return nil
	}
	st.accepted, st.silent = nil, false
	if rebind {
		st.ack8At = time.Time{}
	}
	return fish
}

// dueHold drops a confirmed bite nobody struck within the hold timeout.
func (f *fishing) dueHold(rod []byte, st *rodBite) {
	if !st.inWater || st.holdDeadline.IsZero() {
		return
	}
	if st.accepted == nil || st.clicks > 0 || st.fightCount > 0 || st.fightHad {
		st.holdDeadline = time.Time{}
		return
	}
	if f.now().Before(st.holdDeadline) {
		return
	}
	st.holdDeadline = time.Time{}
	f.fishLeft(rod, st)
}

// fight handles 14/8: 01 15 00 00 00 then d0, d1 and the hooked weight (kg).
func (f *fishing) fight(args []byte) {
	rod := bytes.Clone(firstRod(args))
	f.mu.Lock()
	defer f.mu.Unlock()
	st := f.rods[string(rod)]
	if st == nil || st.rehookPending {
		return
	}
	st.fightCount++
	st.fightLast = f.now()
	i := bytes.Index(args, []byte{1, 0x15, 0, 0, 0})
	if i < 0 || i+17 > len(args) {
		return
	}
	var snap [3]float64
	for n := range snap {
		snap[n] = float64(math.Float32frombits(le.Uint32(args[i+5+4*n:])))
	}
	st.fightState = &snap
	f.rehook(rod, st, &snap, false)
}

// lift handles 14/9: each right-click lift during a bite or fight.
func (f *fishing) lift(args []byte) {
	rod := bytes.Clone(firstRod(args))
	if f.liftLocked(rod) {
		f.releaseSnag(rod)
	}
}

// liftLocked counts the lift and reports whether it frees a snag.
func (f *fishing) liftLocked(rod []byte) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	st := f.rods[string(rod)]
	if st == nil {
		return false
	}
	if snagged(st, f.now()) {
		// Lifting a snagged rig: after 2-4 lifts the lure shakes off.
		st.snagClicks++
		if st.snagThreshold == 0 {
			st.snagThreshold = snagRoll(f.rng)
		}
		if st.snagClicks >= st.snagThreshold {
			st.tensionSince, st.tensionLast, st.snagUntil = time.Time{}, time.Time{}, time.Time{}
			st.tensionCount, st.snagClicks, st.snagThreshold, st.tensionFired = 0, 0, 0, false
			return true
		}
		return false
	}
	st.clicks++
	st.holdDeadline = time.Time{}
	if st.clicks == 1 {
		st.biteAt, st.pullSecs, st.fightHad = f.now(), 0, false
	}
	return false
}

// strike handles 14/11, the strike after a bite; it never schedules a fish.
func (f *fishing) strike(args []byte) {
	f.mu.Lock()
	defer f.mu.Unlock()
	st := f.rods[string(firstRod(args))]
	if st == nil {
		return
	}
	st.pullSecs, st.clicks, st.biteAt = 0, 1, f.now()
	st.fightCount, st.fightState, st.fightHad = 0, nil, false
	st.holdDeadline = time.Time{}
}

// selected re-pushes the fish already biting a rod the player switches to;
// the client only accepts 14/14 for the held rod.
func (f *fishing) selected(rod []byte, rebind bool) {
	f.mu.Lock()
	changed := f.held != string(rod)
	f.held = string(rod)
	f.mu.Unlock()
	if len(rod) == 16 && (changed || !rebind) {
		f.repush(rod, 0.8, rebind)
	}
}

func (f *fishing) repush(rod []byte, delay float64, allowRebind bool) {
	rod = bytes.Clone(rod)
	f.mu.Lock()
	st := f.rods[string(rod)]
	if st == nil || !st.inWater || st.fish == nil || st.rehookPending {
		f.mu.Unlock()
		return
	}
	if !st.ack8At.IsZero() || st.accepted != nil {
		if allowRebind && st.clicks == 0 && st.fightCount == 0 && st.rebindCount < biteRebindMaxCount {
			st.rebindCount++
			f.armResume(st, "rebind", biteRebindMin, biteRebindMax)
		}
		f.mu.Unlock()
		return
	}
	if st.clicks > 0 || f.now().Sub(st.repushAt).Seconds() < 1.5 {
		f.mu.Unlock()
		return
	}
	st.repushAt, st.rejected = f.now(), time.Time{}
	fish := st.fish
	f.mu.Unlock()
	if gear, err := f.s.rodGear(f.user, rod); err == nil {
		f.schedule(rod, gear, delay, scheduleOpts{reuse: fish})
	}
}
