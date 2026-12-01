package main

import (
	"bytes"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"math"
	"math/rand/v2"
	"path/filepath"
	"strconv"
	"time"

	"github.com/google/uuid"
)

// 17/9 tension rules (handlers module constants and rf4state.wear).
const (
	tensionGap         = 3.0  // seconds between reports of one continuous overload
	tensionBreakAfter  = 3.0  // seconds of continuous overload that break a piece
	fightActiveSeconds = 6.0  // a 14/8 this recent means a fight, not a snag
	snagHoldSeconds    = 90.0 // continuous reports keep the rod snagged this long
	pullBreakSeconds   = 3.0  // landing: lifts beyond the strike that may break
	pullKgPerSecond    = 1.0
	brakeDeadband      = 1.05 // line load beyond drag that slips the spool
	brakeMaxTick       = 2.0
	brakeFirstTick     = 0.3
	brakeSlipSeconds   = 41.7
	brakeTotal         = 250000.0
)

// Wear part each breakable piece loses (wear.GEAR_PARTS).
var gearParts = map[string]string{"rod": "rod.blank", "reel": "reel.gear", "line": "line", "leader": "leader", "hook": "hook", "lure_hook": "hook"}

// Rig classes lost below a broken piece (handlers.CASCADE_DROP).
var cascadeDrop = map[string][]int{"line": {13, 15, 12, 17, 27}, "leader": {13, 15, 12, 17, 27}, "hook": {12, 27}}

type tensionReport struct {
	load, threshold, drag float64
	fighting, ok          bool
}

// parseTension reads 17/9: [container?, rod, reported piece, DTO23]. The
// second GUID is the piece the client's physics broke, if any.
func parseTension(args []byte) (rod, reported []byte, rep tensionReport) {
	var guids [][]byte
	for i := 2; i < len(args); {
		switch args[i] {
		case 0x0c:
			if i+17 > len(args) {
				i = len(args)
				continue
			}
			guids = append(guids, args[i+1:i+17])
			i += 17
		case 0x0d, 0x10, 0x13:
			i += 5
		case 0x11:
			i += 9
		case 0x00:
			i++
		default:
			i = len(args)
		}
	}
	if len(guids) > 0 {
		rod = guids[0]
	}
	if len(guids) > 1 {
		reported = guids[1]
	}
	if at := bytes.Index(args, object(23)); at >= 0 && at+5+22 <= len(args) {
		b := args[at+5:]
		f := func(off int) float64 { return float64(math.Float32frombits(le.Uint32(b[off:]))) }
		rep = tensionReport{load: f(1), threshold: f(5), drag: f(9), fighting: b[21] != 0, ok: true}
	}
	return
}

// tension handles 17/9: brake slip wear, the snag window and breaking the
// reported (else weakest) piece after a sustained overload.
func (f *fishing) tension(args []byte) {
	rod, reported, rep := parseTension(args)
	f.mu.Lock()
	st := f.rods[string(rod)]
	if st == nil {
		f.mu.Unlock()
		return
	}
	now := f.now()
	slip := 0.0
	switch {
	case !rep.ok || !rep.fighting || math.IsNaN(rep.load) || math.IsInf(rep.load, 0) || math.IsNaN(rep.drag) || math.IsInf(rep.drag, 0) || rep.drag <= 0:
		st.brakeSlipAt = time.Time{}
	case rep.load <= rep.drag*brakeDeadband:
		st.brakeSlipAt = now
	default:
		slip = brakeFirstTick
		if !st.brakeSlipAt.IsZero() {
			// Float Unix seconds, as the baseline subtracts time.time() values.
			slip = max(0, min(brakeMaxTick, unixSeconds(now)-unixSeconds(st.brakeSlipAt)))
		}
		st.brakeSlipAt = now
	}
	// tension.observe: one continuous overload window per rod.
	continuous := (!st.tensionLast.IsZero() || st.tensionCount > 0) && now.Sub(st.tensionLast).Seconds() >= 0 && now.Sub(st.tensionLast).Seconds() <= tensionGap
	if !continuous {
		st.tensionSince = now
	}
	st.tensionLast = now
	st.tensionCount++
	if continuous && !(!st.fightLast.IsZero() && now.Sub(st.fightLast).Seconds() <= fightActiveSeconds) {
		st.snagUntil = now.Add(snagHoldSeconds * time.Second)
	}
	if rep.ok {
		report := rep
		st.report = &report
	}
	duration := now.Sub(st.tensionSince).Seconds()
	fire := duration >= tensionBreakAfter && !st.tensionFired
	f.mu.Unlock()
	if slip > 0 {
		f.slipBrake(rod, slip)
	}
	if !fire {
		return
	}
	result, err := f.breakPiece(rod, duration, true, reported, rep)
	if err != nil {
		log.Printf("17/9 断裂判定失败: %v", err)
		return
	}
	f.mu.Lock()
	if cur := f.rods[string(rod)]; cur != nil {
		cur.tensionCount = 0
		if result != nil && result.broken {
			cur.tensionFired = true
		}
	}
	f.mu.Unlock()
}

// slipBrake is handlers._wear_brake_slip: a slipping spool wears the drag
// by its setting's curve; an exhausted drag ends the cast.
func (f *fishing) slipBrake(rod []byte, seconds float64) {
	s := f.s
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return
	}
	defer tx.Rollback()
	casts := s.catalog.castRules()
	r := castReader{tx, f.user, &casts, s.accounts.classes}
	rodItem, err := r.item(rod)
	if err != nil {
		return
	}
	rig, err := r.rig(rod, rodItem)
	if err != nil || len(rig.reel) != 16 || bytes.Equal(rig.reel, make([]byte, 16)) {
		return
	}
	assets, err := loadRigAssets()
	if err != nil {
		return
	}
	items, err := s.readBackpack(tx, f.user, false)
	if err != nil {
		return
	}
	reel, ok := packIndex(items)[string(rig.reel)]
	if !ok || reel.tpl == nil {
		return
	}
	parts := assets.Parts[reel.tpl.ID]
	if !reel.owned {
		if p, found := assets.Parts[fmt.Sprintf("%x", rig.reel)]; found {
			parts = p
		}
	}
	hasBrake := false
	for _, p := range parts {
		hasBrake = hasBrake || p == "reel.brake"
	}
	if !hasBrake {
		return
	}
	setting := rigSetting(tx, f.user, rod, "cneblbfjidi")
	// wear.add_brake_slip(dt / durability_factor): factor = 100 / oil percent.
	factor := 100 / (s.reelOilWear(tx, f.user, string(rig.reel), nil) * 100)
	points := brakeSlipRatio(setting) * (seconds / factor / brakeSlipSeconds) * brakeTotal
	if points <= 0 {
		return
	}
	var used float64
	var broken bool
	err = tx.QueryRow("SELECT used,broken FROM item_wear WHERE userid=? AND owner_guid=? AND part='reel.brake'", f.user, rig.reel).Scan(&used, &broken)
	if err != nil && !errors.Is(err, sql.ErrNoRows) || broken {
		return
	}
	used = min(brakeTotal, used+points)
	if _, err = tx.Exec(`INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,?,'reel.brake',?,0,?)
        ON CONFLICT(userid,owner_guid,part) DO UPDATE SET used=excluded.used,broken=excluded.broken,at=excluded.at`,
		f.user, rig.reel, used, time.Now().Unix()); err != nil || tx.Commit() != nil {
		return
	}
	if used >= brakeTotal {
		// A worn-through drag no longer holds a fish: end the cast and rebuild the rig.
		f.endBroken(rod)
		f.pushRig(rod, []string{string(rig.reel)}, nil)
	}
}

func unixSeconds(t time.Time) float64 { return float64(t.Unix()) + float64(t.Nanosecond())/1e9 }

// brakeSlipRatio is wear.brake_slip_ratio: life lost per 41.7 s of slipping.
func brakeSlipRatio(setting int) float64 {
	switch {
	case setting <= 24:
		return 0.000001
	case setting == 25:
		return 0.000025
	case setting == 26:
		return 0.00005
	case setting == 27:
		return 0.000075
	case setting == 28:
		return 0.000095
	}
	return 0.0001
}

// rigSetting reads a saved 17/12-17/15 setting from the rig's extra field.
func rigSetting(tx *sql.Tx, user int64, rod []byte, name string) int {
	var extra string
	if tx.QueryRow("SELECT extra FROM rod_rigs WHERE userid=? AND rod_guid=?", user, rod).Scan(&extra) != nil {
		return 0
	}
	var doc struct{ Settings map[string]json.Number }
	if json.Unmarshal([]byte(extra), &doc) != nil {
		return 0
	}
	n, _ := strconv.Atoi(doc.Settings[name].String())
	return n
}

// lineLossFactor is linebreak's random.uniform(.95, 1.05); tests fix it.
var lineLossFactor = func() float64 { return 0.95 + 0.1*rand.Float64() }

type breakResult struct {
	broken bool
	kind   string
}

type breakEntry struct {
	kind     string
	guid     string
	strength float64
	lure     string
	slot     int
}

// breakPiece is handlers._break_weakest_piece. A 17/9 overload breaks the
// piece the client reported, else the weakest one other than the rod; a
// landing (force=false) breaks it only when the lifts' load reaches it.
func (f *fishing) breakPiece(rod []byte, pull float64, force bool, reported []byte, rep tensionReport) (*breakResult, error) {
	s := f.s
	assets, err := loadRigAssets()
	if err != nil {
		return nil, err
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	items, err := s.readBackpack(tx, f.user, false)
	if err != nil {
		return nil, err
	}
	index := packIndex(items)
	casts := s.catalog.castRules()
	r := castReader{tx, f.user, &casts, s.accounts.classes}
	rodItem, err := r.item(rod)
	if err != nil {
		return nil, err
	}
	rig, err := r.rig(rod, rodItem)
	if err != nil {
		return nil, err
	}
	var entries []breakEntry
	add := func(kind string, guid []byte) error {
		i, ok := index[string(guid)]
		if !ok {
			return nil
		}
		_, broken, err := partCondition(tx, f.user, string(guid), gearParts[kind])
		if err != nil || broken {
			return err
		}
		// The nominal strength wins over the sample element's own value.
		w, _ := assets.wearOf(i)
		strength := w.Strength
		if i.tpl != nil {
			if v, ok := qualTables.strengths[i.tpl.ID]; ok {
				strength = v
			}
		}
		// A replaced blank or gear carries its own breaking point.
		if part := map[string]string{"rod": "rod.blank", "reel": "reel.gear"}[kind]; part != "" {
			if v, ok := overrideStrength(tx, f.user, string(guid), part); ok {
				strength = v
			}
		}
		entries = append(entries, breakEntry{kind: kind, guid: string(guid), strength: strength})
		return nil
	}
	if err = qualTables.load(filepath.Dir(s.catalog.dir)); err != nil {
		return nil, err
	}
	if err = add("rod", rod); err != nil {
		return nil, err
	}
	for kind, g := range map[string][]byte{"reel": rig.reel, "line": rig.line} {
		if len(g) == 16 && !bytes.Equal(g, make([]byte, 16)) {
			if err = add(kind, g); err != nil {
				return nil, err
			}
		}
	}
	for _, c := range rig.comps {
		switch c.class {
		case 13, 15:
			err = add("leader", c.id)
		case 12:
			err = add("hook", c.id)
		}
		if err != nil {
			return nil, err
		}
	}
	for _, c := range rig.comps {
		lure, ok := index[string(c.id)]
		if c.class != 17 || !ok {
			continue
		}
		w, _ := assets.wearOf(lure)
		for _, h := range w.Hooks {
			slot := int(h[0])
			guid, kg := lureHookGUID(lure, slot), h[1]
			var hookGUID []byte
			var hookItem string
			err := tx.QueryRow("SELECT hook_guid,hook_item FROM lure_hooks WHERE userid=? AND lure_guid=? AND slot=?", f.user, c.id, slot).Scan(&hookGUID, &hookItem)
			switch {
			case err == nil && hookItem == "":
				continue
			case err == nil:
				guid = string(hookGUID)
				if hw, ok := assets.Wear[hookItem]; ok && hw.Strength > 0 {
					kg = hw.Strength
				}
			case !errors.Is(err, sql.ErrNoRows):
				return nil, err
			}
			entries = append(entries, breakEntry{kind: "lure_hook", guid: guid, strength: kg, lure: string(c.id), slot: slot})
		}
	}
	var target *breakEntry
	if len(reported) == 16 && !bytes.Equal(reported, make([]byte, 16)) {
		for i := range entries {
			if entries[i].guid == string(reported) && entries[i].strength > 0 {
				target = &entries[i]
				break
			}
		}
	}
	reportedHit := target != nil
	if target == nil {
		weakest := func(skipRod bool) *breakEntry {
			var best *breakEntry
			for i := range entries {
				e := &entries[i]
				if e.strength > 0 && !(skipRod && e.kind == "rod") && (best == nil || e.strength < best.strength) {
					best = e
				}
			}
			return best
		}
		if target = weakest(false); target != nil && target.kind == "rod" {
			// The rod is never broken unless the client reports it.
			target = weakest(true)
		}
	}
	if target == nil {
		return nil, nil
	}
	if force && !reportedHit && rep.ok && rep.threshold > 0 && rep.load+1e-9 < min(rep.threshold, target.strength) {
		return &breakResult{kind: target.kind}, nil
	}
	if !force && (pull < pullBreakSeconds || pull*pullKgPerSecond < target.strength) {
		return &breakResult{kind: target.kind}, nil
	}
	rods, err := savedRods(tx, f.user, true)
	if err != nil {
		return nil, err
	}
	save := rods[string(rod)]
	var removed, refreshed []string
	affected := []string{target.guid}
	switch target.kind {
	case "lure_hook":
		if _, err = tx.Exec(`INSERT OR REPLACE INTO lure_hooks(userid,lure_guid,slot,hook_guid,hook_item,at) VALUES(?,?,?,X'','',?)`,
			f.user, []byte(target.lure), target.slot, time.Now().Unix()); err != nil {
			return nil, err
		}
		// The broken hook lost the fish; the stuck lure leaves the rig.
		if save != nil {
			for _, c := range save.comps {
				if c.class == 17 && c.guid != [16]byte{} {
					affected = append(affected, string(c.guid[:]))
				}
			}
			save.comps = filterComps(save.comps, func(c savedComponent) bool { return c.class == 17 })
			if err = save.save(tx, f.user); err != nil {
				return nil, err
			}
		}
		affected = append(affected, target.lure)
	case "line":
		left, err := s.loseLine(tx, f.user, index[target.guid], f.castDist(rod))
		if err != nil {
			return nil, err
		}
		if left == 0 {
			removed = append(removed, target.guid)
			if save != nil {
				save.extra["line"] = json.RawMessage("null")
			}
		}
	default:
		if err = breakGear(tx, f.user, target.guid, gearParts[target.kind]); err != nil {
			return nil, err
		}
	}
	if drop := cascadeDrop[target.kind]; drop != nil && save != nil {
		baits := map[string]bool{}
		var doomed []string
		save.comps = filterComps(save.comps, func(c savedComponent) bool {
			for _, cls := range drop {
				if int(c.class) == cls && c.guid != [16]byte{} {
					doomed = append(doomed, string(c.guid[:]))
					baits[string(c.guid[:])] = c.class == 27
					return true
				}
			}
			return false
		})
		if err = save.save(tx, f.user); err != nil {
			return nil, err
		}
		for _, g := range doomed {
			if i, ok := index[g]; ok && i.tpl != nil && i.tpl.Rod == nil {
				var hooks *sql.Rows
				if hooks, err = tx.Query("SELECT hook_guid FROM lure_hooks WHERE userid=? AND lure_guid=? AND hook_item<>''", f.user, []byte(g)); err != nil {
					return nil, err
				}
				for hooks.Next() {
					var h []byte
					if hooks.Scan(&h) == nil && len(h) == 16 {
						doomed = append(doomed, string(h))
					}
				}
				hooks.Close()
			}
		}
		for _, g := range doomed {
			i, ok := index[g]
			if !ok {
				continue
			}
			left, err := dropItem(tx, f.user, i, baits[g])
			if err != nil {
				return nil, err
			}
			if left > 0 {
				refreshed = append(refreshed, g)
			} else {
				removed = append(removed, g)
			}
		}
	} else if save != nil && target.kind == "line" {
		if err = save.save(tx, f.user); err != nil {
			return nil, err
		}
	}
	if err = tx.Commit(); err != nil {
		return nil, err
	}
	log.Printf("断裂：%s %x（%.2f kg），受力 %.1f 秒，下游丢失 %d 件", target.kind, target.guid, target.strength, pull, len(removed))
	f.endBroken(rod)
	f.pushRig(rod, append(affected, refreshed...), removed)
	return &breakResult{broken: true, kind: target.kind}, nil
}

func filterComps(comps []savedComponent, drop func(savedComponent) bool) []savedComponent {
	out := comps[:0:0]
	for _, c := range comps {
		if !drop(c) {
			out = append(out, c)
		}
	}
	return out
}

// lureHookGUID is the element's GUID of a lure's factory hook slot.
func lureHookGUID(i packItem, slot int) string {
	if i.owned {
		g := uuid.NewSHA1(uuid.NameSpaceOID, []byte(fmt.Sprintf("%x/lurehook/%d", i.guid, slot)))
		return string(g[:])
	}
	if offsets := i.tpl.Hooks[slot]; len(offsets) > 0 {
		return string(i.tpl.Raw[offsets[0] : offsets[0]+16])
	}
	return ""
}

// breakGear is wear.set_broken(broken=True): the part is exhausted, and the
// first broken blank or reel part counts in the profile statistics.
func breakGear(tx *sql.Tx, user int64, owner, part string) error {
	var was, reelDamage int
	_ = tx.QueryRow("SELECT broken FROM item_wear WHERE userid=? AND owner_guid=? AND part=?", user, []byte(owner), part).Scan(&was)
	_ = tx.QueryRow("SELECT count(*) FROM item_wear WHERE userid=? AND owner_guid=? AND part LIKE 'reel.%' AND broken=1", user, []byte(owner)).Scan(&reelDamage)
	limit, factor := wearLimit(part)
	used := 0.0
	if limit > 0 {
		used = limit / max(factor, 1e-12)
	}
	if _, err := tx.Exec(`INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,?,?,?,1,?)
        ON CONFLICT(userid,owner_guid,part) DO UPDATE SET used=excluded.used,broken=excluded.broken,at=excluded.at`,
		user, []byte(owner), part, used, time.Now().Unix()); err != nil {
		return err
	}
	counter := ""
	switch {
	case part == "rod.blank":
		counter = "broken_rods"
	case len(part) > 5 && part[:5] == "reel." && reelDamage == 0:
		counter = "broken_reels"
	}
	if was == 0 && counter != "" {
		_, err := recordActivity(tx, user, counter, fmt.Sprintf("%x", randomBytes(16)))
		return err
	}
	return nil
}

// loseLine is linebreak.apply: the cast distance (+-5%) of line is lost and
// the rest keeps its GUID with proportionally lower condition.
func (s *service) loseLine(tx *sql.Tx, user int64, i packItem, distance float64) (int64, error) {
	current := itemUnits(i)
	if i.owned {
		if err := tx.QueryRow("SELECT count FROM inventory WHERE userid=? AND guid=?", user, []byte(i.guid)).Scan(&current); err != nil {
			return 0, err
		}
	}
	if current <= 0 {
		return 0, errors.New("line has no remaining length")
	}
	limit, _ := wearLimit("line")
	var used float64
	var broken bool
	if err := tx.QueryRow("SELECT used,broken FROM item_wear WHERE userid=? AND owner_guid=? AND part='line'", user, []byte(i.guid)).Scan(&used, &broken); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return 0, err
	}
	if broken || used >= limit {
		return 0, errors.New("line is already unusable")
	}
	lost := int64(1)
	if distance > 0 && distance <= 120 {
		lost = int64(math.RoundToEven(distance * lineLossFactor()))
	}
	lost = min(current, max(1, lost))
	left := current - lost
	if left == 0 {
		used = limit
	} else {
		used = min(limit, used+limit*max(0, 1-used/limit)*float64(lost)/float64(current))
	}
	var err error
	if i.owned {
		_, err = tx.Exec("UPDATE inventory SET count=? WHERE userid=? AND guid=?", left, user, []byte(i.guid))
	} else {
		_, err = tx.Exec("INSERT INTO template_count(userid,guid,count) VALUES(?,?,?) ON CONFLICT(userid,guid) DO UPDATE SET count=excluded.count", user, []byte(i.guid), left)
	}
	if err != nil {
		return 0, err
	}
	if left == 0 {
		if _, err = dropItem(tx, user, i, false); err != nil {
			return 0, err
		}
	}
	_, err = tx.Exec(`INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,?,'line',?,0,?)
        ON CONFLICT(userid,owner_guid,part) DO UPDATE SET used=excluded.used,broken=excluded.broken,at=excluded.at`,
		user, []byte(i.guid), used, time.Now().Unix())
	return left, err
}

// dropItem is _remove_backpack_items for one piece lost with the rig: a
// mounted bait loses one unit, anything else the whole stack.
func dropItem(tx *sql.Tx, user int64, i packItem, bait bool) (int64, error) {
	if i.owned {
		var count int64
		if err := tx.QueryRow("SELECT count FROM inventory WHERE userid=? AND guid=?", user, []byte(i.guid)).Scan(&count); err != nil {
			if errors.Is(err, sql.ErrNoRows) {
				return 0, nil
			}
			return 0, err
		}
		left := int64(0)
		if bait {
			left = count - 1
		}
		if left > 0 {
			_, err := tx.Exec("UPDATE inventory SET count=? WHERE userid=? AND guid=?", left, user, []byte(i.guid))
			return left, err
		}
		_, err := tx.Exec("DELETE FROM inventory WHERE userid=? AND guid=?", user, []byte(i.guid))
		return 0, err
	}
	left := int64(0)
	if bait {
		left = max(0, itemUnits(i)-1)
	}
	if _, err := tx.Exec("INSERT INTO template_count(userid,guid,count) VALUES(?,?,?) ON CONFLICT(userid,guid) DO UPDATE SET count=excluded.count", user, []byte(i.guid), left); err != nil {
		return 0, err
	}
	if left == 0 {
		_, err := tx.Exec("INSERT OR REPLACE INTO discarded(userid,guid,at) VALUES(?,?,?)", user, []byte(i.guid), time.Now().Unix())
		return 0, err
	}
	return left, nil
}

func (f *fishing) castDist(rod []byte) float64 {
	f.mu.Lock()
	defer f.mu.Unlock()
	if st := f.rods[string(rod)]; st != nil && !math.IsNaN(st.dist) {
		return st.dist
	}
	return 0
}

// endBroken is handlers._end_broken_cast: the rod's fish is lost and no
// further piece breaks during this cast.
func (f *fishing) endBroken(rod []byte) {
	f.mu.Lock()
	defer f.mu.Unlock()
	st := f.rods[string(rod)]
	if st == nil || !st.inWater {
		return
	}
	if fish := bytes.Clone(st.fishGUID); st.accepted != nil || st.fightHad {
		go func() { logActivity(f.s.recordEscape(f.user, fish), "逃鱼统计", f.user) }()
	}
	f.endCast(st)
	st.tensionFired = true
}

// pushRig rebuilds the rod and the affected pieces on the client and removes
// lost ones.
func (f *fishing) pushRig(rod []byte, affected, removed []string) {
	if f.push == nil {
		return
	}
	if len(removed) > 0 {
		ids := le.AppendUint16([]byte{3, 3, '5', '2', '4', 1, 0, 6}, uint16(len(removed)))
		for _, g := range removed {
			ids = append(ids, g...)
		}
		_ = f.push(4, 21, append(ids, 1))
	}
	tx, err := f.s.accounts.db.Begin()
	if err != nil {
		return
	}
	defer tx.Rollback()
	gone := map[string]bool{}
	for _, g := range removed {
		gone[g] = true
	}
	guids := []string{string(rod)}
	for _, g := range affected {
		if !gone[g] && g != string(rod) {
			guids = append(guids, g)
		}
	}
	if p, err := f.s.elementsPush(tx, f.user, guids); err == nil {
		_ = f.push(p.main, p.sub, p.payload)
	}
}

// snagRoll is random.randint(2, 4): lifts that free a snag this time.
var snagRoll = func(r *weekRandom) int { return 2 + r.choice(3) }

// snagged is handlers._is_snagged: sustained 17/9 without a recent fight.
func snagged(st *rodBite, now time.Time) bool {
	if !st.fightLast.IsZero() && now.Sub(st.fightLast).Seconds() <= fightActiveSeconds {
		return false
	}
	return st.snagUntil.After(now)
}

// releaseSnag is handlers._release_snag: 2-4 lifts on a snag shake the lure
// off the rig; the lure stays in the backpack. Caller does not hold mu.
func (f *fishing) releaseSnag(rod []byte) {
	tx, err := f.s.accounts.db.Begin()
	if err != nil {
		return
	}
	defer tx.Rollback()
	rods, err := savedRods(tx, f.user, true)
	if err != nil || rods[string(rod)] == nil {
		return
	}
	save := rods[string(rod)]
	var lures []string
	save.comps = filterComps(save.comps, func(c savedComponent) bool {
		if c.class == 17 && c.guid != [16]byte{} {
			lures = append(lures, string(c.guid[:]))
			return true
		}
		return false
	})
	if len(lures) == 0 || save.save(tx, f.user) != nil || tx.Commit() != nil {
		return
	}
	log.Printf("挂底脱困：摘掉拟饵 %d 件（竿 %x）", len(lures), rod[:4])
	f.pushRig(rod, lures, nil)
}
