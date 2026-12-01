package main

import (
	"bytes"
	"database/sql"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/google/uuid"
)

//go:embed cast_defaults.json
var castDefaults []byte

type castRule struct {
	Category    int
	Styles      []string
	Types       []int
	Rods, Reels map[string][]int
	Rigs        map[int][]int
	Caps        map[int]int
	Per, RigPer float64
}
type castItem struct {
	ID, Oil  string
	Parts    map[string]string
	depleted bool
	Rig      json.RawMessage
	Limit    int // Number of native hook slots on models with a fixed slot count.
	Hooks    []int
}
type castCatalog struct {
	Rules             []castRule
	Factory, Captured map[string]castItem
	slots             castSlots
	oils              castOils
	stamps            [2]time.Time
}
type castSlots struct {
	Types  map[int][]int
	Groups map[string]struct {
		Rigs   []int
		Hidden []int `json:"hidden_slots"`
	}
}
type castOils struct {
	Oils map[string]struct {
		Percent float64 `json:"cast_pct"`
	}
}

func (c *castCatalog) load(dir string) error {
	if err := json.Unmarshal(castDefaults, c); err != nil {
		return err
	}
	return c.reload(dir)
}

// Publish complete rule tables. A concurrent cast keeps the maps it started with.
func (c *castCatalog) reload(dir string) error {
	for i, name := range []string{"rig_bait_slots.json", "reel_oils.json"} {
		path := filepath.Join(dir, name)
		info, err := os.Stat(path)
		if err != nil {
			return err
		}
		if info.ModTime() == c.stamps[i] {
			continue
		}
		b, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		if i == 0 {
			var v castSlots
			if err = json.Unmarshal(b, &v); err != nil {
				return err
			}
			c.slots = v
		} else {
			var v castOils
			if err = json.Unmarshal(b, &v); err != nil {
				return err
			}
			c.oils = v
		}
		c.stamps[i] = info.ModTime()
	}
	return nil
}

func (c *catalog) castRules() castCatalog {
	c.mu.Lock()
	defer c.mu.Unlock()
	// An editor may be updating a file while a cast is in flight.
	_ = c.cast.reload(filepath.Dir(c.dir))
	return c.cast
}

func firstCastGUID(args []byte) []byte {
	if len(args) < 2 {
		return nil
	}
	n := int(args[0])
	b := args[2:]
	for range n {
		if len(b) == 0 {
			return nil
		}
		t := b[0]
		b = b[1:]
		skip := 0
		switch t {
		case 0x0c:
			if len(b) >= 16 {
				return b[:16]
			}
			return nil
		case 6:
			if len(b) < 2 {
				return nil
			}
			count := le.Uint16(b)
			b = b[2:]
			if count > 0 {
				if len(b) >= 16 {
					return b[:16]
				}
				return nil
			}
		case 0x14:
			if len(b) == 0 {
				return nil
			}
			skip = 1 + int(b[0])
		case 0x0d, 0x10, 0x13:
			skip = 4
		case 0x11:
			skip = 8
		case 0, 0x0e, 0x0f:
		default:
			return nil
		}
		if skip > len(b) {
			return nil
		}
		b = b[skip:]
	}
	return nil
}

type castReader struct {
	tx      *sql.Tx
	user    int64
	data    *castCatalog
	classes map[string]int
}

func (r castReader) item(id []byte) (castItem, error) {
	if len(id) != 16 {
		return castItem{}, nil
	}
	var sid string
	var count int
	err := r.tx.QueryRow("SELECT item_id,count FROM inventory WHERE userid=? AND guid=? ORDER BY id LIMIT 1", r.user, id).Scan(&sid, &count)
	if errors.Is(err, sql.ErrNoRows) {
		return r.data.Captured[hex.EncodeToString(id)], nil
	}
	if err != nil {
		return castItem{}, err
	}
	item := r.data.Factory[sid]
	if count <= 0 {
		item = castItem{depleted: true}
	}
	item.ID = sid
	return item, nil
}

func (r castReader) fallbackRod() ([]byte, error) {
	var rod []byte
	err := r.tx.QueryRow(`SELECT guid FROM (
        SELECT guid,0 AS priority FROM equipment_slots WHERE userid=? AND slot=4
        UNION ALL SELECT guid,1 FROM held_rod WHERE userid=?
    ) WHERE length(guid)=16 ORDER BY priority LIMIT 1`, r.user, r.user).Scan(&rod)
	if err == nil {
		return rod, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	rows, err := r.tx.Query(`SELECT e.guid,i.item_id,coalesce(i.count,1) FROM equipment_slots e
        LEFT JOIN inventory i ON i.userid=e.userid AND i.guid=e.guid
        WHERE e.userid=? AND length(e.guid)=16 ORDER BY e.at DESC`, r.user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var sid sql.NullString
		var count int
		if err := rows.Scan(&rod, &sid, &count); err != nil {
			return nil, err
		}
		if !sid.Valid {
			sid.String = r.data.Captured[hex.EncodeToString(rod)].ID
		}
		if count > 0 && r.classes[sid.String] == 3 {
			return rod, nil
		}
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	rows, err = r.tx.Query("SELECT guid,item_id FROM inventory WHERE userid=? ORDER BY bought_at DESC,id DESC", r.user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var sid string
		if err := rows.Scan(&rod, &sid); err != nil {
			return nil, err
		}
		if len(rod) == 16 && r.classes[sid] == 3 {
			return rod, nil
		}
	}
	return nil, rows.Err()
}

type castComponent struct {
	class, slot int
	id          []byte
}
type castRig struct {
	kind       int
	line, reel []byte
	comps      []castComponent
}

func guidFromHex(v string) []byte {
	b, err := hex.DecodeString(v)
	if err != nil || len(b) != 16 || bytes.Equal(b, uuid.Nil[:]) {
		return nil
	}
	return b
}

func (r castReader) rig(id []byte, item castItem) (castRig, error) {
	if item.depleted || r.classes[item.ID] != 3 {
		return castRig{}, nil
	}
	var dropped bool
	err := r.tx.QueryRow("SELECT EXISTS(SELECT 1 FROM discarded WHERE userid=? AND guid=?) AND NOT EXISTS(SELECT 1 FROM inventory WHERE userid=? AND guid=?)", r.user, id, r.user, id).Scan(&dropped)
	if err != nil || dropped {
		return castRig{}, err
	}
	var defaults map[string]json.RawMessage
	if len(item.Rig) > 0 {
		raw := item.Rig
		for marker, path := range item.Parts {
			part := uuid.NewSHA1(uuid.NameSpaceOID, []byte(fmt.Sprintf("%x/part%s", id, path)))
			raw = bytes.ReplaceAll(raw, []byte(marker), []byte(hex.EncodeToString(part[:])))
		}
		if err := json.Unmarshal(raw, &defaults); err != nil {
			return castRig{}, err
		}
	}
	var kind int
	var comps, extra string
	err = r.tx.QueryRow("SELECT rig_type,comps,extra FROM rod_rigs WHERE userid=? AND rod_guid=?", r.user, id).Scan(&kind, &comps, &extra)
	if errors.Is(err, sql.ErrNoRows) {
		var name *string
		_ = json.Unmarshal(defaults["type"], &kind)
		_ = json.Unmarshal(defaults["name"], &name)
		comps = string(defaults["comps"])
		if comps == "" {
			comps = "[]"
		}
		for _, k := range []string{"type", "name", "comps"} {
			delete(defaults, k)
		}
		if defaults == nil {
			defaults = map[string]json.RawMessage{}
		}
		raw, _ := json.Marshal(defaults)
		extra = string(raw)
		_, err = r.tx.Exec("INSERT INTO rod_rigs(userid,rod_guid,rig_type,rig_name,comps,extra,at) VALUES(?,?,?,?,?,?,?)", r.user, id, kind, name, comps, extra, time.Now().Unix())
	}
	if err != nil {
		return castRig{}, err
	}
	var parts map[string]json.RawMessage
	_ = json.Unmarshal([]byte(extra), &parts)
	reelField, hasReel := parts["reel"]
	if _, hasLine := parts["line"]; !hasReel && !hasLine {
		reelField = defaults["reel"]
		if len(item.Rig) > 0 {
			if parts == nil {
				parts = map[string]json.RawMessage{}
			}
			parts["line"], parts["reel"] = defaults["line"], reelField
			fixed, err := json.Marshal(parts)
			if err != nil {
				return castRig{}, err
			}
			if _, err = r.tx.Exec("UPDATE rod_rigs SET extra=? WHERE userid=? AND rod_guid=?", string(fixed), r.user, id); err != nil {
				return castRig{}, err
			}
		}
	}
	var reel string
	_ = json.Unmarshal(reelField, &reel)
	var line string
	_ = json.Unmarshal(parts["line"], &line)
	rig := castRig{kind: kind, line: guidFromHex(line), reel: guidFromHex(reel)}
	var entries [][]json.RawMessage
	_ = json.Unmarshal([]byte(comps), &entries)
	for _, row := range entries {
		if len(row) != 3 {
			continue
		}
		var c castComponent
		var guid string
		class, classErr := rigInteger(row[0], 32)
		slot, slotErr := rigInteger(row[2], 32)
		if classErr != nil || slotErr != nil || json.Unmarshal(row[1], &guid) != nil {
			continue
		}
		c.class, c.slot = int(class), int(slot)
		c.id = guidFromHex(guid)
		if c.id != nil && c.slot > 0 && c.slot < 100000 {
			rig.comps = append(rig.comps, c)
		}
	}
	return rig, nil
}

func (c *castCatalog) visible(kind, slot int) bool {
	if kind <= 0 {
		return true
	}
	if hidden, found := c.slots.Types[kind]; found {
		return !slices.Contains(hidden, slot)
	}
	for _, g := range c.slots.Groups {
		if slices.Contains(g.Rigs, kind) {
			return !slices.Contains(g.Hidden, slot)
		}
	}
	return !slices.Contains(c.slots.Groups["default"].Hidden, slot)
}

func (r castReader) lureHook(id []byte) ([]byte, error) {
	item, err := r.item(id)
	if err != nil || item.depleted || r.classes[item.ID] != 17 {
		return nil, err
	}
	slots := map[int][]byte{}
	for _, slot := range item.Hooks {
		guid := uuid.NewSHA1(uuid.NameSpaceOID, []byte(fmt.Sprintf("%x/lurehook/%d", id, slot)))
		slots[slot] = guid[:]
	}
	rows, err := r.tx.Query("SELECT slot,hook_guid,hook_item FROM lure_hooks WHERE userid=? AND lure_guid=?", r.user, id)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var slot int
		var guid []byte
		var sid string
		if err := rows.Scan(&slot, &guid, &sid); err != nil {
			return nil, err
		}
		if slot < 0 || item.Limit > 0 && slot >= item.Limit {
			continue
		}
		delete(slots, slot)
		if r.classes[sid] == 12 && len(guid) == 16 && !bytes.Equal(guid, uuid.Nil[:]) {
			slots[slot] = guid
		}
	}
	best := math.MaxInt
	var hook []byte
	for slot, guid := range slots {
		if slot < best {
			best, hook = slot, guid
		}
	}
	return hook, rows.Err()
}

func (r castReader) hook(rig castRig) ([]byte, error) {
	for _, c := range rig.comps {
		if c.class == 12 && c.slot == 250 {
			return c.id, nil
		}
	}
	for _, arm := range []bool{false, true} {
		for _, c := range rig.comps {
			if c.class != 17 || arm != (c.slot >= 1001 && c.slot <= 1012) || !r.data.visible(rig.kind, c.slot) {
				continue
			}
			guid, err := r.lureHook(c.id)
			if err != nil || guid != nil {
				return guid, err
			}
		}
	}
	for _, c := range rig.comps {
		if c.class == 12 && r.data.visible(rig.kind, c.slot) {
			return c.id, nil
		}
	}
	return nil, nil
}

func itemPrefix(s string) string {
	p, _, _ := strings.Cut(strings.ToLower(strings.TrimSpace(s)), "_")
	return p
}

func (r castReader) distance(rig castRig, rod string) (float64, error) {
	reel, err := r.item(rig.reel)
	if err != nil {
		return 0, err
	}
	oil := reel.Oil
	if oil != "" {
		var override string
		err := r.tx.QueryRow("SELECT system_id FROM item_part_override WHERE userid=? AND owner_guid=? AND part='reel.oil'", r.user, rig.reel).Scan(&override)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return 0, err
		}
		if r.classes[override] == 10 {
			oil = override
		}
	}
	result := 50.0
	rows, err := r.tx.Query("SELECT category,skill,points FROM skill_points WHERE userid=?", r.user)
	if err != nil {
		return 0, err
	}
	defer rows.Close()
	points := map[[2]int]int{}
	for rows.Next() {
		var cat, skill, n int
		if err := rows.Scan(&cat, &skill, &n); err != nil {
			return 0, err
		}
		points[[2]int{cat, skill}] = n
	}
	if err := rows.Err(); err != nil {
		return 0, err
	}
	prefix := itemPrefix(rod)
	category := 0
	for _, rule := range r.data.Rules {
		if slices.Contains(rule.Styles, prefix) {
			category = rule.Category
			break
		}
	}
	for _, rule := range r.data.Rules {
		if category != rule.Category && (category != 0 || !slices.Contains(rule.Types, rig.kind)) {
			continue
		}
		level := func(ids []int) int {
			best := 0
			for _, id := range ids {
				best = max(best, min(points[[2]int{rule.Category, id}], rule.Caps[id]))
			}
			return best
		}
		rodSkills, reelSkills, rigSkills := rule.Rods[prefix], rule.Reels[itemPrefix(reel.ID)], rule.Rigs[rig.kind]
		if rule.Category == 1 {
			if len(rodSkills) == 0 {
				rodSkills = rigSkills
			}
			rigSkills = nil
			if strings.HasPrefix(strings.ToLower(reel.ID), "spin") {
				reelSkills = rule.Reels["spin"]
			}
		}
		result *= 1 + rule.Per*float64(level(rodSkills)+level(reelSkills)) + rule.RigPer*float64(level(rigSkills))
	}
	return result * (1 + r.data.oils.Oils[oil].Percent/100), nil
}

func (s *service) castParameters(user int64, args []byte) ([]byte, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	rules := s.catalog.castRules()
	r := castReader{tx, user, &rules, s.accounts.classes}
	rod := firstCastGUID(args)
	if rod == nil {
		rod, err = r.fallbackRod()
		if err != nil {
			return nil, err
		}
	}
	target := 50.0
	var hook []byte
	if rod != nil {
		item, err := r.item(rod)
		if err != nil {
			return nil, err
		}
		rig, err := r.rig(rod, item)
		if err != nil {
			return nil, err
		}
		hook, err = r.hook(rig)
		if err != nil {
			return nil, err
		}
		target, err = r.distance(rig, item.ID)
		if err != nil {
			return nil, err
		}
	}
	out := bytes.Clone(s.catalog.castTemplate)
	clear(out[5:21])
	copy(out[5:21], rod)
	le.PutUint32(out[21:25], math.Float32bits(float32(target)))
	clear(out[29:45])
	copy(out[29:45], hook)
	return out, tx.Commit()
}
