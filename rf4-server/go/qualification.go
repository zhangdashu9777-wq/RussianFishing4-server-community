package main

import (
	"bytes"
	"crypto/sha1"
	"database/sql"
	"encoding/csv"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
)

const qualificationSchema = `CREATE TABLE IF NOT EXISTS qualification_jig_catches(userid INTEGER NOT NULL,condition_id INTEGER NOT NULL,
    match_key TEXT NOT NULL,guid BLOB NOT NULL,rig_type INTEGER NOT NULL,PRIMARY KEY(userid,condition_id,match_key));
    CREATE TABLE IF NOT EXISTS qualification_badges(userid INTEGER NOT NULL,qualification_id INTEGER NOT NULL,
    stage INTEGER NOT NULL,awarded_at REAL,PRIMARY KEY(userid,qualification_id,stage));
    CREATE TABLE IF NOT EXISTS profile_awards(userid INTEGER NOT NULL,award_key TEXT NOT NULL,guid BLOB NOT NULL CHECK(length(guid)=16),
    item_id TEXT NOT NULL,awarded_at REAL,source TEXT NOT NULL,flags INTEGER NOT NULL DEFAULT 0,position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(userid,award_key),UNIQUE(userid,guid));`

// Allowance on the minimum bait depth (metres), see qualificationawards.
const qualificationDepthTolerance = 0.5

// One condition's raw native fields (qualification_defs.json raw_fields).
type qualRule struct {
	ID        int      `json:"cahhdnicmbn"`
	Target    int      `json:"ljnnpokapig"`
	Mode      int      `json:"kecjbbmcegl"`
	PlaceFlag int      `json:"nfgfflpekpb"`
	RodTypes  []int    `json:"kmhbdgfcbfd"`
	Powers    []int    `json:"bpcdghohdlf"`
	Rigs      []int    `json:"aijfabckckk"`
	Grades    []int    `json:"llnemibmadi"`
	Places    []string `json:"kpibcoeckpk"`
	Species   []string `json:"okjbdjjgihe"`
	Named     []string `json:"ogdmdeepomp"`
	LureTypes []int    `json:"imppbceanki"`
	BaitKinds []int    `json:"miodejimbap"`
	Rarities  []int    `json:"lpijominkpi"`
	LineKinds []int    `json:"kgdcbmmmana"`
	Lower     float64  `json:"lmpohjeehpe"`
	Upper     float64  `json:"ohffepleknl"`
	LowMM     float64  `json:"adfoflagmpf"`
	HighCM    float64  `json:"dggdjkodemm"`
	Depth     float64  `json:"bajehibbpok"`
	Distance  float64  `json:"pnjgebkoipk"`
	LineCap   float64  `json:"nhceminnkcd"`
	MinXP     int64    `json:"fhhfilahffi"`
	Drift     int      `json:"ejpaclaplhg"`
	LureSize  int      `json:"ifjkeifehfm"`
}

type qualCategory struct {
	ID      int
	stages  [][]qualRule
	cup     string
	rewards []string
}

type baitClass struct {
	prefix, name, family string
	length               float64
}

type qualData struct {
	once       sync.Once
	err        error
	categories []qualCategory
	targets    map[int]int
	lures      map[string]baitClass
	baits      map[string]baitClass
	lureSizes  map[string]int
	powers     map[string]int
	strengths  map[string]float64
}

var qualTables qualData

// Category-level rod enums (celffbjpmma) each qualification accepts.
var qualRodTypes = map[int][]int{
	1: {1, 2, 6, 12}, 2: {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16}, 3: nil,
	4: {3}, 5: {4, 5}, 6: {9, 10}, 7: {11, 13, 14}, 8: {15, 16},
}

var lurePrefixTypes = map[string][]int{"spinner": {1, 20}, "spinnerbaits": {1, 20}, "spoon": {2}, "crank": {4}, "crankbaits": {4},
	"plug": {4}, "jerkbaits": {4, 7}, "topwater": {5}, "popper": {5}, "poppers": {5}}
var lureNameTypes = []struct {
	key   string
	types []int
}{{"spinner", []int{1, 20}}, {"spoon", []int{2}}, {"crank", []int{4}}, {"wobbler", []int{4}}, {"jerk", []int{4, 7}},
	{"topwater", []int{5}}, {"popper", []int{5}}}
var baitPrefixKinds = map[string][]int{"bloodworm": {2}, "maggot": {2}, "fly": {7}, "maybug": {7}, "gadfly": {7}, "caddisfly": {7},
	"cricket": {7}, "plt": {8, 9}, "boils": {8, 9}, "zbb": {8}, "zbs": {8}, "crn": {10}}
var baitNameKinds = []struct {
	key   string
	kinds []int
}{{"红虫", []int{2}}, {"蛆", []int{2}}, {"幼虫", []int{2}}, {"苍蝇", []int{7}}, {"马蝇", []int{7}}, {"甲虫", []int{7}},
	{"蟋蟀", []int{7}}, {"蚱蜢", []int{7}}, {"蜉蝣", []int{7}}, {"颗粒", []int{8, 9}}, {"玉米", []int{10}}}

func readBaitCSV(path string, name string) map[string]baitClass {
	out := map[string]baitClass{}
	raw, err := os.ReadFile(path)
	if err != nil {
		return out
	}
	rows, err := csv.NewReader(bytes.NewReader(bytes.TrimPrefix(raw, []byte("\xef\xbb\xbf")))).ReadAll()
	if err != nil || len(rows) == 0 {
		return out
	}
	col := map[string]int{}
	for i, h := range rows[0] {
		col[h] = i
	}
	get := func(r []string, k string) string {
		if i, ok := col[k]; ok && i < len(r) {
			return r[i]
		}
		return ""
	}
	for _, r := range rows[1:] {
		length, err := strconv.ParseFloat(strings.TrimSpace(get(r, "length_mm")), 64)
		if err != nil || !(length > 0) {
			length = 0
		}
		out[get(r, "system_id")] = baitClass{strings.ToLower(strings.TrimSpace(get(r, "system_prefix"))), get(r, name),
			strings.TrimSpace(get(r, "family_id")), length}
	}
	return out
}

func (q *qualData) load(dir string) error {
	q.once.Do(func() {
		var defs struct {
			Qualifications []struct {
				ID     int
				Stages []struct {
					Tasks []struct {
						Conditions []struct {
							Raw qualRule `json:"raw_fields"`
						}
					}
				}
				Rewards []string `json:"reward_items"`
			}
		}
		raw, err := os.ReadFile(filepath.Join(dir, "qualification_defs.json"))
		if err == nil {
			err = json.Unmarshal(raw, &defs)
		}
		if err != nil {
			q.err = err
			return
		}
		q.targets = map[int]int{}
		for _, c := range defs.Qualifications {
			if len(c.Rewards) == 0 {
				q.err = errors.New("qualification without a cup")
				return
			}
			cat := qualCategory{ID: c.ID, cup: c.Rewards[0], rewards: c.Rewards}
			for _, s := range c.Stages {
				var rules []qualRule
				for _, t := range s.Tasks {
					for _, cond := range t.Conditions {
						rules = append(rules, cond.Raw)
						q.targets[cond.Raw.ID] = cond.Raw.Target
					}
				}
				cat.stages = append(cat.stages, rules)
			}
			q.categories = append(q.categories, cat)
		}
		root := filepath.Dir(dir)
		q.lures = readBaitCSV(filepath.Join(root, "lures.csv"), "name_en")
		q.baits = readBaitCSV(filepath.Join(root, "baits.csv"), "name_zh")
		q.lureSizes, q.powers, q.strengths = map[string]int{}, map[string]int{}, map[string]float64{}
		var full struct {
			Items []struct {
				I   int64
				S50 string
				Ext []string
			}
		}
		var items map[string][]int64
		if raw, err := os.ReadFile(filepath.Join(dir, "item_defs_full.json")); err == nil && json.Unmarshal(raw, &full) == nil {
			ext := map[int64][]string{}
			for _, it := range full.Items {
				ext[it.I] = it.Ext
				if it.S50 != "" && len(it.Ext) >= 2 {
					if v, err := strconv.ParseUint(strings.TrimPrefix(it.Ext[1], "0x"), 16, 64); err == nil && v>>32 > 0 && v>>32 <= 6 {
						q.lureSizes[it.S50] = int(v >> 32)
					}
				}
			}
			if raw, err := os.ReadFile(filepath.Join(dir, "item_defs.json")); err == nil && json.Unmarshal(raw, &items) == nil {
				for sid, d := range items {
					if len(d) < 2 || d[1] != 3 || len(ext[d[0]]) <= 6 {
						continue
					}
					if v, err := strconv.ParseUint(strings.TrimPrefix(ext[d[0]][6], "0x"), 16, 64); err == nil {
						q.powers[sid] = int(v & 0xffffffff)
					}
				}
			}
		}
		var strength struct{ Items map[string]any }
		if raw, err := os.ReadFile(filepath.Join(dir, "item_strength.json")); err == nil && json.Unmarshal(raw, &strength) == nil {
			for k, v := range strength.Items {
				if f, ok := v.(float64); ok && f > 0 {
					q.strengths[k] = f
				}
			}
		}
	})
	return q.err
}

func (q *qualData) lureTypes(bait string) []int {
	row, ok := q.lures[bait]
	if !ok {
		return nil
	}
	if t := lurePrefixTypes[row.prefix]; t != nil {
		return t
	}
	name := strings.ToLower(row.name)
	for _, k := range lureNameTypes {
		if strings.Contains(name, k.key) {
			return k.types
		}
	}
	return nil
}

func (q *qualData) baitKinds(bait string) []int {
	row, ok := q.baits[bait]
	if !ok {
		return nil
	}
	if k := baitPrefixKinds[row.prefix]; k != nil {
		return k
	}
	for _, k := range baitNameKinds {
		if strings.Contains(row.name, k.key) {
			return k.kinds
		}
	}
	return nil
}

func intersects(a, b []int) bool {
	for _, v := range a {
		if slices.Contains(b, v) {
			return true
		}
	}
	return false
}

// qualCatch is the catch_history row a qualification condition judges.
type qualCatch struct {
	species, place, bait string
	hasBait              bool
	weight               int64
	grade, rarity, xp    sql.NullInt64
	caughtAt             sql.NullFloat64
	level                int64
}

// qualContext is the live cast state; nil pointers are unknown.
type qualContext struct {
	rigType, rodType    int
	rodPower, lineKind  *int
	castDist, depth     *float64
	lineStrength        *float64
	lureSize, animation *int
	fromShore           *bool
	gameHour            int
}

// matches is qualificationawards._matches: known data is strict, unknown
// data lets the catch count.
func (q *qualData) matches(r qualRule, f qualCatch, x qualContext) bool {
	if len(r.RodTypes) > 0 && x.rodType != 0 && !slices.Contains(r.RodTypes, x.rodType) {
		return false
	}
	if len(r.Powers) > 0 && (x.rodPower == nil || !slices.Contains(r.Powers, *x.rodPower)) {
		return false
	}
	if len(r.Rigs) > 0 && !slices.Contains(r.Rigs, x.rigType) {
		return false
	}
	if len(r.Grades) > 0 && (!f.grade.Valid || !slices.Contains(r.Grades, int(f.grade.Int64))) {
		return false
	}
	if len(r.Places) > 0 && !slices.Contains(r.Places, f.place) {
		return false
	}
	if len(r.Species) > 0 && !slices.ContainsFunc(r.Species, func(s string) bool { return strings.ReplaceAll(s, ".", "_") == f.species }) {
		return false
	}
	if (r.Lower != 0 || r.Upper != 0) && !(r.Lower <= float64(f.weight)/1000 && float64(f.weight)/1000 <= r.Upper) {
		return false
	}
	_, isLure := q.lures[f.bait]
	_, isBait := q.baits[f.bait]
	isLure, isBait = isLure && f.bait != "", isBait && f.bait != ""
	if r.Mode == 1 && f.hasBait {
		if r.ID/1000 == 1 && !isLure || r.ID/1000 == 4 && !isBait {
			return false
		}
	}
	if len(r.Named) > 0 && f.hasBait && !slices.Contains(r.Named, f.bait) {
		return false
	}
	if len(r.LureTypes) > 0 && f.hasBait {
		if types := q.lureTypes(f.bait); types != nil {
			if !intersects(types, r.LureTypes) {
				return false
			}
		} else if isLure || isBait {
			return false
		}
	}
	if len(r.BaitKinds) > 0 && f.hasBait {
		if kinds := q.baitKinds(f.bait); kinds != nil {
			if !intersects(kinds, r.BaitKinds) {
				return false
			}
		} else if isBait || isLure {
			return false
		}
	}
	lowLimited := 0 < r.LowMM && r.LowMM < 3.0e38
	highLimited := 0 < r.HighCM && r.HighCM < 3.0e38
	if (lowLimited || highLimited) && f.hasBait {
		length, high := 0.0, r.HighCM
		switch {
		case isLure:
			length, high = q.lures[f.bait].length, r.HighCM*10
		case isBait:
			length = q.baits[f.bait].length
		}
		if length > 0 && (lowLimited && length < r.LowMM || highLimited && length > high) {
			return false
		}
	}
	if len(r.Rarities) > 0 && f.rarity.Valid && !slices.Contains(r.Rarities, int(f.rarity.Int64)) {
		return false
	}
	if len(r.LineKinds) > 0 && x.lineKind != nil && !slices.Contains(r.LineKinds, *x.lineKind) {
		return false
	}
	if r.Distance > 0 && x.castDist != nil && *x.castDist < r.Distance {
		return false
	}
	if r.MinXP != 0 && f.xp.Valid && f.xp.Int64 < r.MinXP {
		return false
	}
	if r.Drift != 0 && (x.animation == nil || *x.animation&r.Drift == 0) {
		return false
	}
	if 0 < r.Depth && r.Depth < 3.0e38 && (x.depth == nil || *x.depth+qualificationDepthTolerance < r.Depth) {
		return false
	}
	if 0 < r.LineCap && r.LineCap < 3.0e38 && (x.lineStrength == nil || *x.lineStrength > r.LineCap) {
		return false
	}
	if r.LureSize != 0 && (x.lureSize == nil || *x.lureSize != r.LureSize) {
		return false
	}
	if r.PlaceFlag != 0 {
		if r.PlaceFlag&1 != 0 && x.fromShore != nil && !*x.fromShore {
			return false
		}
		if r.PlaceFlag&4 != 0 && !(x.gameHour >= 23 || x.gameHour < 4) {
			return false
		}
	}
	return true
}

// matchKey is the condition's de-duplication key; "" cannot count.
func (q *qualData) matchKey(r qualRule, f qualCatch, rigType int, guid []byte) string {
	switch r.Mode {
	case 4:
		return f.species
	case 1:
		if f.bait == "" {
			return ""
		}
		return "bait:" + f.bait
	case 2:
		if _, ok := q.lures[f.bait]; f.bait == "" || !ok {
			return ""
		}
		types := q.lureTypes(f.bait)
		best := -1
		for _, t := range types {
			if (len(r.LureTypes) == 0 || slices.Contains(r.LureTypes, t)) && (best < 0 || t < best) {
				best = t
			}
		}
		if best < 0 {
			return ""
		}
		return fmt.Sprintf("ltype:%d", best)
	case 3:
		if f.bait == "" {
			return ""
		}
		flavor := ""
		if row, ok := q.baits[f.bait]; ok {
			flavor = row.family
			if flavor == "" {
				flavor = strings.TrimRight(strings.TrimRight(f.bait, "0123456789"), "_")
			}
		}
		if flavor == "" {
			flavor = f.bait
		}
		return "flavor:" + flavor
	case 5:
		return fmt.Sprintf("rig:%d", rigType)
	}
	return hex.EncodeToString(guid)
}

// uuid5URL is uuid.uuid5(uuid.NAMESPACE_URL, name).bytes.
func uuid5URL(name string) []byte {
	ns, _ := hex.DecodeString("6ba7b8119dad11d180b400c04fd430c8")
	h := sha1.Sum(append(ns, name...))
	out := h[:16]
	out[6] = out[6]&0x0f | 0x50
	out[8] = out[8]&0x3f | 0x80
	return out
}

// grantProfileAward is profileawards._grant.
func grantProfileAward(tx *sql.Tx, user int64, key, item string, at any, source string) error {
	_, err := tx.Exec(`INSERT OR IGNORE INTO profile_awards(userid,award_key,guid,item_id,awarded_at,source,position)
        VALUES(?,?,?,?,?,?,0)`, user, key, uuid5URL(fmt.Sprintf("rf4:profile-award:%d:%s", user, key)), item, at, source)
	return err
}

// syncQualificationTotal grants the total cup once all eight cups are held.
func (q *qualData) syncTotal(tx *sql.Tx, user int64) error {
	required := map[string]bool{}
	for _, c := range q.categories {
		for _, item := range c.rewards {
			required[item] = true
		}
	}
	rows, err := tx.Query(`SELECT a.item_id,a.awarded_at FROM profile_awards a
        WHERE a.userid=? AND substr(a.item_id,1,5)='qual_' AND (a.source<>'inventory' OR EXISTS(
            SELECT 1 FROM inventory i WHERE i.userid=a.userid AND i.guid=a.guid
            AND i.item_id=a.item_id AND i.count>0 AND NOT EXISTS(
                SELECT 1 FROM discarded d WHERE d.userid=i.userid AND d.guid=i.guid)))`, user)
	if err != nil {
		return err
	}
	cups := map[string]sql.NullFloat64{}
	total := false
	for rows.Next() {
		var item string
		var at sql.NullFloat64
		if err := rows.Scan(&item, &at); err != nil {
			rows.Close()
			return err
		}
		total = total || item == "qual_total_cup"
		if required[item] {
			cups[item] = at
		}
	}
	rows.Close()
	if len(cups) != len(required) || total {
		return nil
	}
	var latest any
	best := math.Inf(-1)
	for _, at := range cups {
		if !at.Valid || at.Float64 == 0 {
			best = math.NaN()
			break
		}
		best = max(best, at.Float64)
	}
	if !math.IsNaN(best) {
		latest = best
	}
	return grantProfileAward(tx, user, "qualification:total", "qual_total_cup", latest, "qualification")
}

// recordQualifications is qualificationawards.record_catch: the first
// unfinished stage of every matching category may advance. It returns the
// conditions this catch added progress to.
func (s *service) recordQualifications(tx *sql.Tx, user int64, guid []byte, x qualContext) ([]int, error) {
	q := &qualTables
	if err := q.load(filepath.Dir(s.catalog.dir)); err != nil {
		return nil, err
	}
	var f qualCatch
	var bait sql.NullString
	var place sql.NullString
	err := tx.QueryRow(`SELECT h.species,h.weight_g,h.grade,h.rarity,h.bait,h.place,h.xp,h.caught_at,a.level FROM catch_history h
        JOIN accounts a ON a.userid=h.userid WHERE h.userid=? AND h.guid=?`, user, guid).Scan(&f.species, &f.weight, &f.grade, &f.rarity,
		&bait, &place, &f.xp, &f.caughtAt, &f.level)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil || f.level < 10 {
		return nil, err
	}
	f.bait, f.hasBait, f.place = bait.String, bait.Valid, place.String
	var done int
	if err = tx.QueryRow("SELECT count(*) FROM qualification_jig_catches WHERE userid=? AND guid=?", user, guid).Scan(&done); err != nil || done > 0 {
		return nil, err
	}
	counts := map[int]int{}
	rows, err := tx.Query("SELECT condition_id,COUNT(*) FROM qualification_jig_catches WHERE userid=? GROUP BY condition_id", user)
	if err != nil {
		return nil, err
	}
	for rows.Next() {
		var id, n int
		if err := rows.Scan(&id, &n); err != nil {
			rows.Close()
			return nil, err
		}
		counts[id] = n
	}
	rows.Close()
	var caught any
	if f.caughtAt.Valid {
		caught = f.caughtAt.Float64
	}
	var advanced []int
	for _, cat := range q.categories {
		if cat.ID != 3 {
			if allowed := qualRodTypes[cat.ID]; len(allowed) > 0 && x.rodType != 0 && !slices.Contains(allowed, x.rodType) {
				continue
			}
		}
		var owned int
		if err := tx.QueryRow("SELECT count(*) FROM profile_awards WHERE userid=? AND item_id=?", user, cat.cup).Scan(&owned); err != nil {
			return nil, err
		}
		if owned > 0 {
			continue
		}
		for number, stage := range cat.stages {
			complete := func() bool {
				for _, r := range stage {
					if counts[r.ID] < r.Target {
						return false
					}
				}
				return true
			}
			if complete() {
				continue
			}
			for _, r := range stage {
				if counts[r.ID] >= r.Target || !q.matches(r, f, x) {
					continue
				}
				key := q.matchKey(r, f, x.rigType, guid)
				if key == "" {
					continue
				}
				res, err := tx.Exec("INSERT OR IGNORE INTO qualification_jig_catches VALUES(?,?,?,?,?)", user, r.ID, key, guid, x.rigType)
				if err != nil {
					return nil, err
				}
				if n, _ := res.RowsAffected(); n > 0 {
					counts[r.ID]++
					if !slices.Contains(advanced, r.ID) {
						advanced = append(advanced, r.ID)
					}
				}
			}
			if complete() {
				if _, err := tx.Exec("INSERT OR IGNORE INTO qualification_badges(userid,qualification_id,stage,awarded_at) VALUES(?,?,?,?)",
					user, cat.ID, number+1, caught); err != nil {
					return nil, err
				}
				if number+1 == len(cat.stages) {
					if err := grantProfileAward(tx, user, fmt.Sprintf("qualification:%d", cat.ID), cat.cup, caught, "qualification"); err != nil {
						return nil, err
					}
					if err := q.syncTotal(tx, user); err != nil {
						return nil, err
					}
				}
			}
			// One landing advances only the current stage of each category.
			break
		}
	}
	return advanced, nil
}

func str8(b []byte, s sql.NullString) []byte {
	if !s.Valid || len(s.String) > 254 {
		return append(b, 0xff)
	}
	return append(append(b, byte(len(s.String))), s.String...)
}

func str32(b []byte, s sql.NullString) []byte {
	if !s.Valid {
		return le.AppendUint32(b, 0x7fffffff)
	}
	return append(le.AppendUint32(b, uint32(len(s.String))), s.String...)
}

// qualificationProgress is qualifications.progress_object (DTO5003): the
// recorded catches and per-condition progress. A non-nil only limits it to
// those conditions, as the 14/4 result shows only what this fish advanced.
func (s *service) qualificationProgress(tx *sql.Tx, user int64, only []int) ([]byte, error) {
	q := &qualTables
	if err := q.load(filepath.Dir(s.catalog.dir)); err != nil {
		return nil, err
	}
	type entry struct {
		guid     []byte
		caughtAt sql.NullFloat64
	}
	rows, err := tx.Query(`SELECT j.condition_id,j.rig_type,h.guid,h.species,h.place,h.grade,h.weight_g,h.length_m,h.bait,h.caught_at
        FROM qualification_jig_catches j JOIN catch_history h ON h.userid=j.userid AND h.guid=j.guid WHERE j.userid=?
        ORDER BY j.condition_id,h.caught_at,h.guid`, user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	seen := map[string]bool{}
	var catches [][]byte
	var order []int
	byCondition := map[int][]entry{}
	for rows.Next() {
		var condition, rig int
		var guid []byte
		var species string
		var place, bait sql.NullString
		var grade sql.NullInt64
		var weight int64
		var length sql.NullFloat64
		var caught sql.NullFloat64
		if err := rows.Scan(&condition, &rig, &guid, &species, &place, &grade, &weight, &length, &bait, &caught); err != nil {
			return nil, err
		}
		if only != nil && !slices.Contains(only, condition) {
			continue
		}
		if _, ok := byCondition[condition]; !ok {
			order = append(order, condition)
		}
		byCondition[condition] = append(byCondition[condition], entry{guid, caught})
		if seen[string(guid)] {
			continue
		}
		seen[string(guid)] = true
		wire := sql.NullString{String: wireSpeciesID(species), Valid: true}
		if bait.Valid && bait.String == "" {
			bait.Valid = false
		}
		c := append(object(5005), guid...)
		c = str8(c, place)
		c = append(c, byte(grade.Int64))
		c = le.AppendUint32(c, math.Float32bits(float32(float64(weight)/1000)))
		c = le.AppendUint32(c, math.Float32bits(float32(length.Float64)))
		c = str8(c, wire)
		c = str32(c, sql.NullString{String: fishDisplayName(filepath.Dir(s.catalog.dir), species), Valid: true})
		c = append(c, 0, byte(rig))
		c = str32(c, bait)
		catches = append(catches, str8(c, wire))
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	out := append(object(5003), object(5012)...)
	out = append(out, 3, 3, '2', '1', '0', 0, 0, 3, 3, '2', '0', '2')
	out = le.AppendUint16(out, uint16(len(catches)))
	for _, c := range catches {
		out = append(out, c...)
	}
	var tasks [][]byte
	for _, condition := range order {
		target := q.targets[condition]
		if target <= 0 {
			continue
		}
		list := byCondition[condition]
		completed := uint64(0)
		if len(list) >= target && list[target-1].caughtAt.Valid && list[target-1].caughtAt.Float64 != 0 {
			completed = catchFiletime(list[target-1].caughtAt.Float64)
		}
		t := le.AppendUint16(object(5004), uint16(condition))
		t = le.AppendUint16(append(t, 6), uint16(len(list)))
		for _, e := range list {
			t = append(t, e.guid...)
		}
		tasks = append(tasks, le.AppendUint64(t, completed))
	}
	out = le.AppendUint16(append(out, 3, 3, '2', '0', '1'), uint16(len(tasks)))
	for _, t := range tasks {
		out = append(out, t...)
	}
	return out, nil
}

// wireSpeciesID is fishids.wire_species_id.
func wireSpeciesID(species string) string {
	for _, sid := range []string{"a.sleeper", "c.carp", "c.roach", "s.orfe", "n.pike", "s.bream", "e.chub", "e.pikeperch"} {
		if strings.ReplaceAll(sid, ".", "_") == species {
			return sid
		}
	}
	return species
}

var fishNames struct {
	once  sync.Once
	names map[string]string
}

// fishDisplayName is qualifications._fish_name: the Chinese name from the
// price table, then the threshold table, else the species ID.
func fishDisplayName(dir, species string) string {
	fishNames.once.Do(func() {
		fishNames.names = map[string]string{}
		var prices struct{ Places json.RawMessage }
		if raw, err := os.ReadFile(filepath.Join(dir, "fish_prices.json")); err == nil && json.Unmarshal(raw, &prices) == nil {
			places, _ := orderedRaw(prices.Places)
			for _, place := range places {
				fish, _ := orderedRaw(place.raw)
				for _, f := range fish {
					var row struct {
						Name any `json:"name_cn"`
					}
					_ = json.Unmarshal(f.raw, &row)
					if n, _ := row.Name.(string); n != "" {
						if _, ok := fishNames.names[f.key]; !ok {
							fishNames.names[f.key] = n
						}
					}
				}
			}
		}
		var thresholds struct {
			Fish map[string]struct {
				Name string `json:"name_cn"`
			}
		}
		if raw, err := os.ReadFile(filepath.Join(dir, "fish_thresholds.json")); err == nil && json.Unmarshal(raw, &thresholds) == nil {
			for sid, row := range thresholds.Fish {
				if _, ok := fishNames.names[sid]; !ok && row.Name != "" {
					fishNames.names[sid] = row.Name
				}
			}
		}
	})
	for _, key := range []string{species, strings.ReplaceAll(species, "_", "."), strings.ReplaceAll(species, ".", "_")} {
		if n := fishNames.names[key]; n != "" {
			return n
		}
	}
	return species
}

// gameHour is weather.game_hour: 150 real seconds per in-game hour.
func gameHour(unix int64) int {
	h := int(math.Floor(float64(unix-weatherAnchor.Unix()) / 150))
	return ((h % 24) + 24) % 24
}
