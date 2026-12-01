package main

import (
	"bytes"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"log"
	"math"
	"math/big"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

// land handles 14/4. Only the rod's last 14/8 snapshot decides a catch: a
// positive hooked weight that matches a fish this server pushed.
func (f *fishing) land(args []byte) ([]byte, error) {
	rod := bytes.Clone(firstRod(args))
	f.mu.Lock()
	st := f.rods[string(rod)]
	var fish *biteFish
	var before rodBite
	// A fish matched from the lost history was settled without the player
	// seeing its catch screen, so it makes no public record notice.
	fromLost := false
	if st != nil {
		before = *st
		snap := st.fightState
		st.fightState = nil
		if snap != nil && snap[2] >= fightWeightMinKg && before.inWater {
			history := append([]*biteFish(nil), st.pushed...)
			for _, lost := range st.lost {
				known := false
				for _, h := range history {
					known = known || h == lost
				}
				if !known {
					history = append(history, lost)
				}
			}
			fish = matchLandedFish(st.accepted, history, snap[2])
			for _, lost := range st.lost {
				fromLost = fromLost || fish != nil && lost == fish
			}
		}
		// Retrieving ends this rod's cast; late timers and reports become stale.
		st.gen++
		st.pushGUID, st.pushAt, st.fightCount, st.inWater = nil, time.Time{}, 0, false
		st.ack8At, st.fightHad, st.rehookUntil, st.rehookCount = time.Time{}, false, time.Time{}, 0
		st.rehookPending, st.biteLost, st.lost = false, false, nil
		st.accepted, st.silent, st.fish, st.pushFish, st.pushed = nil, false, nil, nil, nil
	}
	f.mu.Unlock()
	if fish == nil || len(fish.GUID) != 16 {
		// A PVA stick dissolves on every retrieve, with or without a fish.
		if before.inWater {
			f.consume(rod, 30)
		}
		return f.s.emptyRetrieve(f.user)
	}
	payload, awarded, err := f.s.settleCatch(f.user, rod, castFacts{before.kind, before.dist, before.depth, before.qualAnim, before.fromShore}, fish, time.Now())
	if err != nil {
		// Keep this fish for an explicit retry; nothing was committed.
		f.mu.Lock()
		if cur := f.rods[string(rod)]; cur == st {
			gen := st.gen
			*st = before
			st.gen = gen
		}
		f.mu.Unlock()
		log.Printf("14/4 结算失败，保留当前鱼待重试: %v", err)
		return nil, errors.New("本次鱼获结算失败，鱼获尚未扣除，请重试；若仍失败请提供服务端日志。")
	}
	if awarded {
		if fromLost {
			_, _ = f.s.claimRecordNotices(f.user, fish.GUID)
		} else {
			f.s.publishRecordNotices(f.user, fish.GUID)
		}
		f.s.bumpPity(f.user)
		// Only a committed catch spends bait and the PVA stick.
		f.consume(rod, 30)
		f.consume(rod, 27)
		logActivity(f.s.wearFish(f.user, rod, fish), "上鱼磨损", f.user)
		// Lifts beyond the strike stand for seconds of pull; enough of them break
		// the weakest piece other than the rod.
		if pull := float64(max(0, before.clicks-1)); pull > 0 {
			if _, err := f.breakPiece(rod, pull, false, nil, tensionReport{}); err != nil {
				log.Printf("上鱼断裂判定失败: %v", err)
			}
		}
	}
	return payload, nil
}

// consume spends one rig piece of class and pushes the backpack changes;
// a failure never undoes the landed fish.
func (f *fishing) consume(rod []byte, class int) {
	pushes, err := f.s.consumeRigStock(f.user, rod, class)
	if err != nil {
		log.Printf("钓具消耗失败 class=%d userid=%d: %v", class, f.user, err)
		return
	}
	for _, p := range pushes {
		if f.push != nil {
			_ = f.push(p.main, p.sub, p.payload)
		}
	}
}

// bumpPity is pity.bump after a committed catch.
func (s *service) bumpPity(user int64) {
	tables, err := s.catalog.bites.load()
	if err != nil {
		return
	}
	p := tables.pity()
	if !p.enabled {
		return
	}
	var count int64
	_ = s.accounts.db.QueryRow("SELECT count FROM bite_pity WHERE userid=?", user).Scan(&count)
	number := int(count%int64(max(1, p.cycle))) + 1
	var hit [4]int
	for i := range pityNodes {
		if p.nodes[i] != 0 && number == p.nodes[i] {
			hit[i] = 1
			break
		}
	}
	_, err = s.accounts.db.Exec(`INSERT INTO bite_pity(userid,count,star,super,rare_star,rare_super,at) VALUES(?,1,?,?,?,?,?)
        ON CONFLICT(userid) DO UPDATE SET count=bite_pity.count+1, star=bite_pity.star+excluded.star, super=bite_pity.super+excluded.super,
        rare_star=bite_pity.rare_star+excluded.rare_star, rare_super=bite_pity.rare_super+excluded.rare_super, at=excluded.at`,
		user, hit[0], hit[1], hit[2], hit[3], time.Now().Unix())
	if err != nil {
		log.Printf("发鱼保底计数失败: %v", err)
	}
}

// rigBait is the system ID of the lure (class 17), else the bait (class 27),
// in a slot this rig type shows.
func (r castReader) rigBait(rig castRig) (string, error) {
	for _, class := range []int{17, 27} {
		for _, c := range rig.comps {
			if c.class != class || !r.data.visible(rig.kind, c.slot) {
				continue
			}
			item, err := r.item(c.id)
			if err != nil {
				return "", err
			}
			if item.ID != "" {
				return item.ID, nil
			}
		}
	}
	return "", nil
}

func nullable[T comparable](v T) any {
	var zero T
	if v == zero {
		return nil
	}
	return v
}

type catchResult struct {
	gain, levels, points int64
	breakdown            map[string]any
	awarded              bool
	skills               []skillChange
	card                 *cardReward
	qualified            []int
}

// qualificationFacts gathers what qualification conditions judge: the rig and
// rod enums, rod power, main line kind and strength, lure size and the cast.
func (s *service) qualificationFacts(r castReader, rig castRig, rodID, bait string, facts castFacts, stamp int64) (qualContext, error) {
	dir := filepath.Dir(s.catalog.dir)
	q := &qualTables
	if err := q.load(dir); err != nil {
		return qualContext{}, err
	}
	x := qualContext{rigType: rig.kind, gameHour: gameHour(stamp), animation: facts.anim, fromShore: facts.fromShore}
	if v, ok := rodType(dir, rodID); ok {
		x.rodType = v
	}
	if p, ok := q.powers[rodID]; ok {
		x.rodPower = &p
	}
	if len(rig.line) == 16 {
		line, err := r.item(rig.line)
		if err != nil {
			return qualContext{}, err
		}
		if k, ok := lineKind(line.ID); ok {
			x.lineKind = &k
		}
		if v, ok := q.strengths[line.ID]; ok {
			x.lineStrength = &v
		}
	}
	if !math.IsNaN(facts.dist) {
		x.castDist = &facts.dist
	}
	if facts.depth > 0 && !math.IsInf(facts.depth, 0) {
		x.depth = &facts.depth
	}
	if v, ok := q.lureSizes[bait]; ok {
		x.lureSize = &v
	}
	return x, nil
}

// lineKind is items.line_kind: 1 nylon, 2 fluorocarbon, 0 other known lines.
func lineKind(id string) (int, bool) {
	switch {
	case strings.HasPrefix(id, "mono_"), strings.HasPrefix(id, "pom_mono"):
		return 1, true
	case strings.HasPrefix(id, "fluoro_"):
		return 2, true
	case strings.HasPrefix(id, "braid_"), strings.HasPrefix(id, "wireline_"), strings.HasPrefix(id, "surv_"):
		return 0, true
	}
	return 0, false
}

// settleCatch commits one landed fish exactly once and builds the 14/4 result.
// castFacts is the rod's cast state at landing; NaN and nil are unknown.
type castFacts struct {
	rigKind     int
	dist, depth float64
	anim        *int
	fromShore   *bool
}

func (s *service) settleCatch(user int64, rod []byte, facts castFacts, fish *biteFish, now time.Time) ([]byte, bool, error) {
	rigKind := facts.rigKind
	rules, err := s.catalog.xp.load()
	if err != nil {
		return nil, false, err
	}
	economy, err := s.catalog.market.load()
	if err != nil {
		return nil, false, err
	}
	prices, err := readXPPrices(filepath.Dir(s.catalog.dir))
	if err != nil {
		return nil, false, err
	}
	s.sessionTouch(user)
	caughtAt := float64(now.Unix()) + float64(now.Nanosecond())/1e9
	stamp := int64(caughtAt)
	place := s.currentPlace(user)
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, false, err
	}
	defer tx.Rollback()
	casts := s.catalog.castRules()
	r := castReader{tx, user, &casts, s.accounts.classes}
	rodItem, err := r.item(rod)
	if err != nil {
		return nil, false, err
	}
	rig, err := r.rig(rod, rodItem)
	if err != nil {
		return nil, false, err
	}
	bait, err := r.rigBait(rig)
	if err != nil {
		return nil, false, err
	}
	var exp, level int64
	if err = tx.QueryRow("SELECT exp,level FROM accounts WHERE userid=?", user).Scan(&exp, &level); err != nil {
		return nil, false, err
	}
	res := catchResult{}
	var oldXP int64
	var oldJSON string
	err = tx.QueryRow("SELECT xp,breakdown_json FROM catch_xp_awards WHERE userid=? AND guid=?", user, fish.GUID).Scan(&oldXP, &oldJSON)
	switch {
	case err == nil:
		// A replayed landing returns the first award's result without a new reward.
		res.gain = oldXP
		_ = json.Unmarshal([]byte(oldJSON), &res.breakdown)
	case errors.Is(err, sql.ErrNoRows):
		res, err = s.awardCatch(tx, rules, economy, prices, user, exp, level, fish, rodItem.ID, bait, place, rigKind, caughtAt, stamp)
		if err != nil {
			return nil, false, err
		}
		// Premium and happy hour each double the skill progress of this fish.
		multiplier := floatOf(res.breakdown["premium_multiplier"]) * floatOf(res.breakdown["happy_hour_multiplier"])
		res.skills, err = s.awardCatchSkills(tx, user, fish.GUID, catchSkillCategories(rodItem.ID, rig.kind), multiplier)
		if err != nil {
			return nil, false, err
		}
		if err = s.prepareRecordNotices(tx, user, fish.GUID); err != nil {
			return nil, false, err
		}
		if res.card, err = s.rollCatchCard(tx, user, fish, place, stamp); err != nil {
			return nil, false, err
		}
		if err = s.syncProfileAwards(tx, user); err != nil {
			return nil, false, err
		}
		x, err := s.qualificationFacts(r, rig, rodItem.ID, bait, facts, stamp)
		if err != nil {
			return nil, false, err
		}
		if res.qualified, err = s.recordQualifications(tx, user, fish.GUID, x); err != nil {
			return nil, false, err
		}
	default:
		return nil, false, err
	}
	payload, err := s.catchPayload(tx, user, fish, rodItem.ID, place, caughtAt, res, now)
	if err != nil {
		return nil, false, err
	}
	return payload, res.awarded, tx.Commit()
}

func (s *service) awardCatch(tx *sql.Tx, rules *xpRules, economy *economy, prices *xpPrices, user, exp, level int64,
	fish *biteFish, rodID, bait, place string, rigKind int, caughtAt float64, stamp int64) (catchResult, error) {
	var premiumUntil, happyUntil int64
	err := tx.QueryRow("SELECT premium_until,happy_hour_until FROM xp_entitlements WHERE userid=?", user).Scan(&premiumUntil, &happyUntil)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return catchResult{}, err
	}
	daily, err := happyHourActive(tx, user, stamp)
	if err != nil {
		return catchResult{}, err
	}
	drink, err := s.drinkStatusOf(tx, user)
	if err != nil {
		return catchResult{}, err
	}
	gain, b, err := rules.calculateXP(economy, prices, xpInput{species: fish.Species, place: place, rod: rodID,
		method: rodFishingStyle(rodID), weightG: fish.WeightG, premium: premiumUntil > stamp, happy: daily || happyUntil > stamp,
		drinkLimit: s.catalog.drinkLimit(), drink: &drink})
	if err != nil {
		return catchResult{}, err
	}
	before := rules.progress(exp, level)
	baseline := exp
	if before.start != nil {
		baseline = max(exp, *before.start)
	}
	b["baseline_adjustment"] = baseline - exp
	total := baseline + gain
	if total < baseline {
		return catchResult{}, errors.New("total XP exceeds the signed 64-bit range")
	}
	after := rules.progress(total, level)
	if _, err = tx.Exec(`INSERT INTO catch_xp_awards(userid,guid,species,weight_g,xp,total_after,level_after,breakdown_json,place,awarded_at)
        VALUES(?,?,?,?,?,?,?,?,?,?)`, user, fish.GUID, fish.Species, fish.WeightG, gain, total, after.level, pyJSON(b), nullable(place), stamp); err != nil {
		return catchResult{}, err
	}
	if _, err = tx.Exec("UPDATE accounts SET exp=?,level=? WHERE userid=?", total, after.level, user); err != nil {
		return catchResult{}, err
	}
	var rarity any
	if fish.Rarity != nil {
		rarity = *fish.Rarity
	}
	// corf.remember_catch: pending until kept, released or sold.
	if _, err = tx.Exec(`INSERT OR IGNORE INTO catch_pending(userid,guid,system_id,weight_g,length_m,fish_size,place,caught_at,bait,rarity,namedfish_id)
        SELECT ?,?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM corf WHERE userid=? AND guid=?)
        AND NOT EXISTS (SELECT 1 FROM catch_dispositions WHERE userid=? AND guid=?)`,
		user, fish.GUID, fish.Species, fish.WeightG, fish.LengthM, fish.CatchSize, nullable(place), caughtAt, nullable(bait), rarity, nil,
		user, fish.GUID, user, fish.GUID); err != nil {
		return catchResult{}, err
	}
	if _, err = tx.Exec("DELETE FROM catch_pending WHERE userid=? AND caught_at<?", user, caughtAt-86400); err != nil {
		return catchResult{}, err
	}
	if _, err = tx.Exec(`DELETE FROM catch_pending WHERE userid=? AND guid NOT IN (
        SELECT guid FROM catch_pending WHERE userid=? ORDER BY caught_at DESC, guid ASC LIMIT 64)`, user, user); err != nil {
		return catchResult{}, err
	}
	if _, err = tx.Exec("INSERT OR IGNORE INTO ranking_catches VALUES(?,?,?,?)", user, fish.GUID, nullable(bait), fish.CatchSize); err != nil {
		return catchResult{}, err
	}
	// playerrecords.record_capture: the permanent personal history row.
	method, _ := b["fishing_method"].(string)
	switch method {
	case "float", "spin", "bottom", "sea":
	default:
		method = ""
	}
	var rodEnum any
	if rodID != "" {
		v, _ := rodType(filepath.Dir(s.catalog.dir), rodID)
		rodEnum = v
	}
	if rarity == nil {
		if row, ok := economy.fishPrice(place, fish.Species); ok {
			rarity = row.rarityCode()
		}
	}
	if _, err = tx.Exec(`INSERT OR IGNORE INTO catch_history(userid,guid,species,weight_g,length_m,grade,rarity,bait,place,caught_at,xp,
        fishing_method,rod_type,rig_type,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'live')`,
		user, fish.GUID, strings.ReplaceAll(fish.Species, ".", "_"), fish.WeightG, fish.LengthM, nullable(fish.CatchSize), rarity,
		nullable(bait), nullable(place), caughtAt, gain, nullable(method), rodEnum, rigKind); err != nil {
		return catchResult{}, err
	}
	return catchResult{gain: gain, levels: max(0, after.level-before.level),
		points: max(0, skillPointsFor(after.level)-skillPointsFor(before.level)), breakdown: b, awarded: true}, nil
}

func skillPointsFor(level int64) int64 {
	return min(max(level-1, 0), 18) + 2*min(max(level-19, 0), 10) + 3*min(max(level-29, 0), 10) + 4*max(level-39, 0)
}

// recordRanges is catchrecords.ranges: record weights excluding this catch.
func recordRanges(tx *sql.Tx, user int64, species, place string, caughtAt float64, guid []byte) (map[string]int64, error) {
	var cutoff int64
	if err := tx.QueryRow("SELECT after_rowid FROM record_epoch WHERE name='v1'").Scan(&cutoff); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	t := int64(caughtAt)
	day := t / 86400
	since, until := (day-(day+3)%7)*86400, t+1
	species = strings.ReplaceAll(species, ".", "_")
	var personal, weekly, pond, absolute, history int64
	err := tx.QueryRow(`SELECT COALESCE(MAX(CASE WHEN userid=? THEN weight_g END),0),
        COALESCE(MAX(CASE WHEN rowid>? AND awarded_at>=? AND awarded_at<? THEN weight_g END),0),
        COALESCE(MAX(CASE WHEN rowid>? AND place=? THEN weight_g END),0),
        COALESCE(MAX(CASE WHEN rowid>? THEN weight_g END),0)
        FROM catch_xp_awards WHERE replace(species,'.','_')=? AND weight_g>0 AND NOT (userid=? AND guid=?)`,
		user, cutoff, since, until, cutoff, place, cutoff, species, user, guid).Scan(&personal, &weekly, &pond, &absolute)
	if err != nil {
		return nil, err
	}
	err = tx.QueryRow(`SELECT COALESCE(MAX(weight_g),0) FROM catch_history WHERE userid=? AND replace(species,'.','_')=?
        AND weight_g>0 AND NOT (userid=? AND guid=?)`, user, species, user, guid).Scan(&history)
	if err != nil {
		return nil, err
	}
	if place == "" {
		pond = 0
	}
	return map[string]int64{"personal_g": max(personal, history), "weekly_g": weekly, "pond_g": pond, "absolute_g": absolute}, nil
}

var rodGradeRe = regexp.MustCompile(`(\d+)(UL|ML|L)`)

// rodGradeKind is drinkxp._rod_grade_kind: UL=1, L=2, ML=3, else 0.
func rodGradeKind(rod string, multiplier float64) int {
	if rod == "" {
		return 0
	}
	lower := strings.ToLower(rod)
	for _, p := range []string{"picker_", "feeder_", "pilkr_"} {
		if strings.HasPrefix(lower, p) {
			return 0
		}
	}
	probe := strings.ReplaceAll(strings.ToUpper(rod), "ULL", "UL")
	kinds := map[string]int{"UL": 1, "ML": 3, "L": 2}
	letter := func(i int) bool { return i < len(probe) && probe[i] >= 'A' && probe[i] <= 'Z' }
	for _, m := range rodGradeRe.FindAllStringSubmatchIndex(probe, -1) {
		// Python backtracks the alternation when (?![A-Z]) fails.
		for _, alt := range []string{"UL", "ML", "L"} {
			end := m[3] + len(alt)
			if strings.HasPrefix(probe[m[3]:], alt) && !letter(end) {
				return kinds[alt]
			}
		}
	}
	for _, seg := range strings.Split(probe, "_") {
		if k, ok := kinds[seg]; ok {
			return k
		}
	}
	for i := 0; i < len(probe); {
		if !letter(i) {
			i++
			continue
		}
		j := i
		for letter(j) {
			j++
		}
		switch probe[i:j] {
		case "XH", "MH", "H", "M":
			return 0
		}
		i = j
	}
	switch math.Round(multiplier*1e4) / 1e4 {
	case 2:
		return 1
	case 1.5:
		return 2
	case 1.25:
		return 3
	}
	return 0
}

func pyRat(v any) *big.Rat {
	f, ok := v.(float64)
	if p, isPy := v.(pyFloat); isPy {
		f, ok = float64(p), true
	}
	if !ok || f == 0 {
		return big.NewRat(1, 1)
	}
	d, _ := pyDecString(pyRepr(f))
	return d.rat()
}

// roundHalfEven is Python round() for a Fraction.
func roundHalfEven(r *big.Rat) int64 {
	floor := new(big.Int).Div(r.Num(), r.Denom())
	frac := new(big.Rat).Sub(r, new(big.Rat).SetInt(floor))
	switch frac.Cmp(half) {
	case 1:
		floor.Add(floor, big.NewInt(1))
	case 0:
		if floor.Bit(0) == 1 {
			floor.Add(floor, big.NewInt(1))
		}
	}
	return floor.Int64()
}

// resultBonusItems is drinkxp.result_bonus_items for an account without drinks.
func resultBonusItems(total int64, b map[string]any, rod string, drinks drinkRules) []byte {
	out := []byte{3, 2, '3', '1', 0, 0}
	if total <= 0 {
		return out
	}
	equipment, premium, happy := pyRat(b["equipment_multiplier"]), pyRat(b["premium_multiplier"]), pyRat(b["happy_hour_multiplier"])
	drink := pyRat(b["drink_multiplier"])
	product := new(big.Rat).Mul(drink, equipment)
	product.Mul(product, premium).Mul(product, happy)
	if product.Cmp(big.NewRat(1, 1e9)) < 0 {
		product = big.NewRat(1, 1e9)
	}
	core := roundHalfEven(new(big.Rat).Quo(new(big.Rat).SetInt64(total), product))
	diff := total - core
	if diff <= 0 {
		return out
	}
	one := big.NewRat(1, 1)
	type factor struct {
		kind  int
		value *big.Rat
	}
	var factors []factor
	if detail, ok := b["drink"].(map[string]any); ok {
		for _, e := range []struct {
			key  string
			kind int
		}{{"alcohol_percent", orInt(drinks.Result.AlcoholType, 55)}, {"nonalcohol_percent", orInt(drinks.Result.NonAlcohol, 59)}} {
			if p := pyRat(detail[e.key]); detail[e.key] != nil && floatOf(detail[e.key]) > 0 {
				factors = append(factors, factor{e.kind, new(big.Rat).Quo(p, big.NewRat(100, 1))})
			}
		}
	}
	if equipment.Cmp(one) > 0 {
		f, _ := equipment.Float64()
		kind := rodGradeKind(rod, f)
		if kind == 0 {
			kind = 56
		}
		factors = append(factors, factor{kind, new(big.Rat).Sub(equipment, one)})
	}
	if premium.Cmp(one) > 0 {
		factors = append(factors, factor{4, new(big.Rat).Sub(premium, one)})
	}
	if happy.Cmp(one) > 0 {
		factors = append(factors, factor{orInt(drinks.Result.ExpType, 57), new(big.Rat).Sub(happy, one)})
	}
	weight := new(big.Rat)
	for _, f := range factors {
		weight.Add(weight, f.value)
	}
	if weight.Sign() <= 0 {
		return out
	}
	var rows [][]byte
	used, cumulative := int64(0), new(big.Rat)
	for _, f := range factors {
		cumulative.Add(cumulative, f.value)
		target := roundHalfEven(new(big.Rat).Quo(new(big.Rat).Mul(new(big.Rat).SetInt64(diff), cumulative), weight))
		xp := target - used
		used = target
		if xp > 0 {
			pct, _ := new(big.Rat).Mul(f.value, big.NewRat(100, 1)).Float64()
			pct = math.RoundToEven(pct*1e4) / 1e4
			row := le.AppendUint32(object(111), math.Float32bits(float32(pct)))
			row = append(row, make([]byte, 16)...)
			row = le.AppendUint64(row, uint64(xp))
			rows = append(rows, append(row, 9, byte(f.kind), 0))
		}
	}
	out = le.AppendUint16([]byte{3, 2, '3', '1'}, uint16(len(rows)))
	for _, r := range rows {
		out = append(out, r...)
	}
	return out
}

// catchPayload rewrites the official 14/4 sample (DTO801) for this fish:
// rulers, catch progress, the fish, empty qualification progress, skills,
// the after-award profile and the held rod.
func (s *service) catchPayload(tx *sql.Tx, user int64, fish *biteFish, rodID, place string, caughtAt float64, res catchResult, now time.Time) ([]byte, error) {
	t := s.catalog.catchTemplate
	economy, err := s.catalog.market.load()
	if err != nil {
		return nil, err
	}
	rulers := [7]int64{}
	if row, ok := economy.fishPrice(place, fish.Species); ok {
		for i, d := range []*decimal{row.Valuable, row.Trophy, row.Super} {
			if d != nil {
				f, _ := d.Float64()
				rulers[i] = int64(math.RoundToEven(f * 1000))
			}
		}
	} else {
		rulers[0], rulers[1], rulers[2] = fish.ValuableG, fish.TrophyG, fish.SuperG
	}
	records, err := recordRanges(tx, user, fish.Species, place, caughtAt, fish.GUID)
	if err != nil {
		return nil, err
	}
	rulers[3], rulers[4], rulers[5], rulers[6] = records["absolute_g"], records["pond_g"], records["weekly_g"], records["personal_g"]
	out := append([]byte(nil), t[:17]...)
	for _, v := range rulers {
		if v < 0 || v >= 1<<31 {
			return nil, errors.New("invalid fish ruler")
		}
		out = le.AppendUint32(out, uint32(v))
	}
	out = append(out, t[45:53]...)
	// 310: this catch's XP, levels gained, skill progress, skill points.
	category, skillGain, unlocks := catchSkillValues(res.skills, primarySkillCategory(rodID))
	progress := le.AppendUint64(object(310), uint64(res.gain))
	progress = le.AppendUint32(progress, uint32(res.levels))
	progress = append(progress, category)
	progress = le.AppendUint32(progress, math.Float32bits(skillGain))
	progress = append(progress, unlocks...)
	progress = le.AppendUint32(progress, uint32(res.points))
	out = append(out, progress...)
	out = append(out, resultBonusItems(res.gain, res.breakdown, rodID, loadDrinkRules(s.dataDir()))...)
	fishBytes, err := s.catchFish(t[86:222], fish, caughtAt)
	if err != nil {
		return nil, err
	}
	out = append(out, fishBytes...)
	out = append(out, t[222:230]...)
	// gjadbgfnnef: only the qualification conditions this fish advanced.
	qualification, err := s.qualificationProgress(tx, user, append([]int{}, res.qualified...))
	if err != nil {
		return nil, err
	}
	out = append(out, qualification...)
	// jofdadhnlgd: the drink "reward" cards (811), from the stored breakdown.
	drinks := loadDrinkRules(s.dataDir())
	var cards [][2]int64
	if detail, ok := res.breakdown["drink"].(map[string]any); ok {
		base := floatOf(res.breakdown["base_xp"]) * floatOf(res.breakdown["catch_xp_multiplier"])
		if res.breakdown["base_xp"] == nil {
			base = 0
		}
		cards = drinkRewardRows(drinks, base, percentOf(detail["alcohol_percent"]), percentOf(detail["nonalcohol_percent"]))
	}
	if len(cards) > 0 {
		alias := []byte(drinks.Result.RewardAlias)
		if len(alias) == 0 || len(alias) > 3 || strings.Trim(string(alias), "0123456789") != "" {
			alias = []byte("173")
		}
		out = le.AppendUint16(append(append(out, 3, byte(len(alias))), alias...), uint16(len(cards)))
		for _, c := range cards {
			card := le.AppendUint32(append(object(811), byte(c[0])), uint32(int32(c[1])))
			out = append(append(out, card...), 0, 0)
		}
	} else {
		out = append(out, t[287])
	}
	out = append(out, t[288])
	skills, err := readSkillSnapshot(tx, user, s.catalog.skills.extra)
	if err != nil {
		return nil, err
	}
	encoded := s.catalog.skills.encode(skills)
	out = append(out, encoded[9:len(encoded)-9]...)
	p, err := loadScenePlayer(tx, user)
	if err != nil {
		return nil, err
	}
	profile, err := s.profile(tx, p, 3, now, s.catalog.scene.temperature(place, now))
	if err != nil {
		return nil, err
	}
	out = append(out, profile...)
	// iingicaldbk: a newly won card enters the result's new-item array.
	if res.card != nil {
		out = append(out, 3, 2, '6', '1', 1, 0)
		out = append(out, res.card.object...)
	} else {
		out = append(out, 0)
	}
	held, err := s.heldRodArray(tx, user)
	if err != nil {
		return nil, err
	}
	out = append(out, held...)
	return append(out, 0), nil
}

// catchFish is bitefish._rewrite_catch_object plus fish_time.rewrite on the
// template's DTO25 (c.carp, parent flag 0).
func (s *service) catchFish(tpl []byte, fish *biteFish, caughtAt float64) ([]byte, error) {
	n := int(tpl[5])
	rest := bytes.Clone(tpl[6+n+10:])
	if len(rest) < 108 || !matchesCatchTemplate(rest[56:72]) || !bytes.Equal(rest[26:34], []byte("\x07worm_01")) || rest[72] != 0 {
		return nil, errors.New("unexpected 14/4 fish template")
	}
	if len(fish.Species) > 254 || fish.WeightG > math.MaxInt32 {
		return nil, errors.New("invalid landed fish")
	}
	rarity := tpl[6+n+9]
	if fish.Rarity != nil {
		rarity = byte(*fish.Rarity)
	}
	out := append(object(25), byte(len(fish.Species)))
	out = append(out, fish.Species...)
	out = le.AppendUint32(out, uint32(int32(fish.WeightG)))
	out = le.AppendUint32(out, math.Float32bits(float32(fish.LengthM)))
	out = append(out, byte(fish.CatchSize), rarity)
	filetime := catchFiletime(caughtAt)
	le.PutUint64(rest[0:], filetime)
	rest[25] = 0
	if fish.CatchSize >= 2 {
		rest[25] = 1
	}
	copy(rest[56:72], fish.GUID)
	le.PutUint64(rest[86:], fishRevision())
	le.PutUint64(rest[94:], filetime)
	if fish.CatchSize == 4 && s.catalog.namedEnabled() {
		rest[104] |= 0x40
	}
	return append(out, rest...), nil
}

// Compare a fingerprint so the source snapshot does not bundle the captured identifier.
func matchesCatchTemplate(id []byte) bool {
	digest := sha256.Sum256(id)
	return hex.EncodeToString(digest[:]) == "e05a05922e93e0cd792387569b1015d8324d85407e12fd3d1d307beba38e6705"
}

// heldRodArray is the sanitized 801 item array: the held rod, refreshed.
func (s *service) heldRodArray(tx *sql.Tx, user int64) ([]byte, error) {
	r := castReader{tx, user, &s.catalog.cast, s.accounts.classes}
	rod, err := r.fallbackRod()
	if err != nil {
		return nil, err
	}
	if len(rod) == 16 {
		items, err := s.backpackItems(tx, user)
		if err != nil {
			return nil, err
		}
		for _, i := range items {
			if i.guid == string(rod) && i.tpl != nil {
				el, err := s.inventoryElement(tx, user, i, nil, true)
				if err != nil {
					return nil, err
				}
				return append(le.AppendUint16([]byte{3, 2, '6', '1'}, 1), el...), nil
			}
		}
	}
	return []byte{3, 2, '6', '1', 0, 0}, nil
}

func (c *catalog) drinkLimit() int64 {
	var rules struct {
		Max *int64 `json:"max_portions"`
	}
	raw, err := os.ReadFile(filepath.Join(filepath.Dir(c.dir), "drink_xp_rules.json"))
	if err == nil && json.Unmarshal(raw, &rules) == nil && rules.Max != nil {
		return *rules.Max
	}
	return 50
}

func (c *catalog) namedEnabled() bool {
	var rules struct{ Enabled bool }
	raw, err := os.ReadFile(filepath.Join(filepath.Dir(c.dir), "namedfish_rules.json"))
	return err == nil && json.Unmarshal(raw, &rules) == nil && rules.Enabled
}
