package main

import (
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"log"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

const activitySchema = `CREATE TABLE IF NOT EXISTS player_activity(userid INTEGER PRIMARY KEY,online_seconds INTEGER NOT NULL DEFAULT 0,
    casts INTEGER NOT NULL DEFAULT 0,escaped_fish INTEGER NOT NULL DEFAULT 0,broken_rods INTEGER NOT NULL DEFAULT 0,
    broken_reels INTEGER NOT NULL DEFAULT 0,cafe_orders INTEGER NOT NULL DEFAULT 0,competitions_played INTEGER NOT NULL DEFAULT 0,
    competitions_won INTEGER NOT NULL DEFAULT 0,cast_distance_m REAL NOT NULL DEFAULT 0,cast_rod_id TEXT,cast_reel_id TEXT,
    cast_rod_type INTEGER NOT NULL DEFAULT 0,cast_reel_type INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS player_activity_events(userid INTEGER NOT NULL,kind TEXT NOT NULL,event_id TEXT NOT NULL,
    at INTEGER NOT NULL,PRIMARY KEY(userid,kind,event_id));`

// recordActivity is playerstats.record: count one server event once.
func recordActivity(tx *sql.Tx, user int64, kind, event string) (bool, error) {
	switch kind {
	case "casts", "escaped_fish", "broken_rods", "broken_reels", "cafe_orders", "competitions_played", "competitions_won":
	default:
		return false, errors.New("unknown activity counter")
	}
	res, err := tx.Exec("INSERT OR IGNORE INTO player_activity_events VALUES(?,?,?,?)", user, kind, event, time.Now().Unix())
	if err != nil {
		return false, err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return false, nil
	}
	if _, err = tx.Exec("INSERT OR IGNORE INTO player_activity(userid) VALUES(?)", user); err != nil {
		return false, err
	}
	_, err = tx.Exec("UPDATE player_activity SET "+kind+"="+kind+"+1 WHERE userid=?", user)
	return err == nil, err
}

var equipmentTypes struct {
	once sync.Once
	ext  map[int64][]string
	defs map[string][]int64
}

// castingEquipmentTypes is playerrecords.casting_equipment_types: the rod
// enum at definition offset 164 and the reel enum at 224.
func castingEquipmentTypes(dir, rod, reel string) (int, int) {
	equipmentTypes.once.Do(func() {
		equipmentTypes.ext = map[int64][]string{}
		var full struct {
			Items []struct {
				I   int64
				Ext []string
			}
		}
		if raw, err := os.ReadFile(filepath.Join(dir, "item_defs_full.json")); err == nil && json.Unmarshal(raw, &full) == nil {
			for _, it := range full.Items {
				equipmentTypes.ext[it.I] = it.Ext
			}
		}
		if raw, err := os.ReadFile(filepath.Join(dir, "item_defs.json")); err == nil {
			_ = json.Unmarshal(raw, &equipmentTypes.defs)
		}
	})
	value := func(sid string, class, offset int64) int {
		d := equipmentTypes.defs[sid]
		if sid == "" || len(d) < 2 || d[1] != class {
			return 0
		}
		words := equipmentTypes.ext[d[0]]
		index, shift := (offset-96)/8, 8*((offset-96)%8)
		if int64(len(words)) <= index {
			return 0
		}
		v, err := strconv.ParseUint(strings.TrimPrefix(words[index], "0x"), 16, 64)
		if err != nil {
			return 0
		}
		return int(v>>shift) & 255
	}
	return value(rod, 3, 164), value(reel, 6, 224)
}

// recordCast is playerstats.record_cast: count the cast and keep the
// farthest validated distance with the rod and reel that made it.
func (s *service) recordCast(user int64, rod []byte, dist float64) error {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	casts := s.catalog.castRules()
	r := castReader{tx, user, &casts, s.accounts.classes}
	rodItem, err := r.item(rod)
	if err != nil {
		return err
	}
	rig, err := r.rig(rod, rodItem)
	if err != nil {
		return err
	}
	reelID := ""
	if len(rig.reel) == 16 {
		reel, err := r.item(rig.reel)
		if err != nil {
			return err
		}
		reelID = reel.ID
	}
	rodType, reelType := castingEquipmentTypes(filepath.Dir(s.catalog.dir), rodItem.ID, reelID)
	counted, err := recordActivity(tx, user, "casts", "14/2:"+hex.EncodeToString(randomBytes(16)))
	if err != nil || !counted {
		return err
	}
	if dist > 0 && dist <= 10000 && rodItem.ID != "" {
		if _, err = tx.Exec(`UPDATE player_activity SET cast_distance_m=?,cast_rod_id=?,cast_reel_id=?,cast_rod_type=?,cast_reel_type=?
            WHERE userid=? AND cast_distance_m<?`, dist, rodItem.ID, nullable(reelID), rodType, reelType, user, dist); err != nil {
			return err
		}
	}
	return tx.Commit()
}

// recordEscape is playerstats.record_escape for an accepted fish that got
// away before any award.
func (s *service) recordEscape(user int64, fish []byte) error {
	if len(fish) != 16 {
		return nil
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	var awarded int
	if err = tx.QueryRow("SELECT count(*) FROM catch_xp_awards WHERE userid=? AND guid=?", user, fish).Scan(&awarded); err != nil || awarded > 0 {
		return err
	}
	if _, err = recordActivity(tx, user, "escaped_fish", hex.EncodeToString(fish)); err != nil {
		return err
	}
	return tx.Commit()
}

// Wear limits per part (wear.LIMITS); parts without a limit never wear.
var wearLimits = map[string]float64{"rod.rings": 30000, "reel.engine": 10000, "reel.gear": 30000, "reel.bearing": 50000,
	"reel.brake": 250000, "reel.spool": 50000, "reel.oil": 15000, "lure.body": 3000, "hook": 25000, "leader": 15000, "line": 15000}

func wearLimit(part string) (float64, float64) {
	if strings.HasPrefix(part, "lure.hook.") {
		return wearLimits["hook"], 0.0001
	}
	if part == "hook" {
		return wearLimits["hook"], 0.0001
	}
	return wearLimits[part], 1
}

// wearFish is handlers._wear_fish without bite groups or breaking: a landed
// fish wears every consumable part of the rod, its reel and the hooks,
// lures, line and leaders in its rig once. Reel parts wear by the oil's
// durability percentage over 100, as the baseline computes it.
func (s *service) wearFish(user int64, rod []byte, bite *biteFish) error {
	assets, err := loadRigAssets()
	if err != nil {
		return err
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	items, err := s.readBackpack(tx, user, false)
	if err != nil {
		return err
	}
	index := packIndex(items)
	casts := s.catalog.castRules()
	reader := castReader{tx, user, &casts, s.accounts.classes}
	rodItem, err := reader.item(rod)
	if err != nil {
		return err
	}
	rig, err := reader.rig(rod, rodItem)
	if err != nil {
		return err
	}
	now := time.Now().Unix()
	tick := func(owner string, amount float64) error {
		i, ok := index[owner]
		if !ok || i.tpl == nil {
			return nil
		}
		parts := assets.Parts[i.tpl.ID]
		if !i.owned {
			if original, ok := assets.Parts[hex.EncodeToString([]byte(owner))]; ok {
				parts = original
			}
		}
		for _, part := range parts {
			limit, factor := wearLimit(part)
			if part == "reel.brake" || limit <= 0 {
				continue
			}
			if slot, ok := strings.CutPrefix(part, "lure.hook."); ok {
				var replacement string
				err := tx.QueryRow("SELECT hook_item FROM lure_hooks WHERE userid=? AND lure_guid=? AND slot=?", user, []byte(owner), slot).Scan(&replacement)
				if err == nil && replacement == "" {
					continue
				}
				if err != nil && !errors.Is(err, sql.ErrNoRows) {
					return err
				}
			}
			var used float64
			var broken bool
			err := tx.QueryRow("SELECT used,broken FROM item_wear WHERE userid=? AND owner_guid=? AND part=?", user, []byte(owner), part).Scan(&used, &broken)
			if err != nil && !errors.Is(err, sql.ErrNoRows) {
				return err
			}
			if broken {
				continue
			}
			used = min(limit/max(factor, 1e-12), used+amount)
			if _, err = tx.Exec(`INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,?,?,?,0,?)
                ON CONFLICT(userid,owner_guid,part) DO UPDATE SET used=excluded.used,broken=excluded.broken,at=excluded.at`,
				user, []byte(owner), part, used, now); err != nil {
				return err
			}
		}
		return nil
	}
	if err = tick(string(rod), 1); err != nil {
		return err
	}
	if len(rig.reel) == 16 && string(rig.reel) != string(make([]byte, 16)) {
		if err = tick(string(rig.reel), s.reelOilWear(tx, user, string(rig.reel), index)); err != nil {
			return err
		}
	}
	for _, c := range rig.comps {
		if len(c.id) != 16 || string(c.id) == string(make([]byte, 16)) {
			continue
		}
		// Lures and hooks wear only in the group the fish bit; the line
		// and leaders serve the whole rig.
		if (c.class == 12 || c.class == 17) && !inBiteGroup(bite, c.slot) {
			continue
		}
		switch c.class {
		case 12, 17, 13, 15:
			if err = tick(string(c.id), 1); err != nil {
				return err
			}
		}
	}
	return tx.Commit()
}

// inBiteGroup: a sea rig's helper arms (slots 1001-1012, four per arm)
// and its main line (the bitten slot and the main hook 250) wear apart.
// Without a known bite point the whole rig wears.
func inBiteGroup(bite *biteFish, slot int) bool {
	if bite == nil || bite.BiteArm == nil {
		return true
	}
	arm := *bite.BiteArm
	if slot >= 1001 && slot <= 1012 {
		return (slot-1001)/4+1 == arm
	}
	if arm > 0 {
		return false
	}
	return slot == bite.BiteSlot || slot == 250
}

// reelOilWear is 1/reeloil.durability_factor of the reel's oil: its
// durability percentage over 100 (1 without a known oil).
func (s *service) reelOilWear(tx *sql.Tx, user int64, reel string, index map[string]packItem) float64 {
	casts := s.catalog.castRules()
	r := castReader{tx, user, &casts, s.accounts.classes}
	item, err := r.item([]byte(reel))
	if err != nil {
		return 1
	}
	oil := item.Oil
	var override string
	if err := tx.QueryRow("SELECT system_id FROM item_part_override WHERE userid=? AND owner_guid=? AND part='reel.oil'", user, []byte(reel)).Scan(&override); err == nil && s.accounts.classes[override] == 10 {
		oil = override
	}
	pct := reelOilDurability(filepath.Dir(s.catalog.dir), oil)
	return pct / 100
}

var reelOils struct {
	mu    sync.Mutex
	stamp time.Time
	pct   map[string]float64
}

func reelOilDurability(dir, oil string) float64 {
	reelOils.mu.Lock()
	defer reelOils.mu.Unlock()
	path := filepath.Join(dir, "reel_oils.json")
	if info, err := os.Stat(path); err == nil && !info.ModTime().Equal(reelOils.stamp) {
		var doc struct {
			Oils map[string]struct {
				Durability *float64 `json:"durability_pct"`
			}
		}
		if raw, err := os.ReadFile(path); err == nil && json.Unmarshal(raw, &doc) == nil {
			reelOils.pct = map[string]float64{}
			for id, o := range doc.Oils {
				if o.Durability != nil {
					reelOils.pct[id] = *o.Durability
				}
			}
			reelOils.stamp = info.ModTime()
		}
	}
	if v, ok := reelOils.pct[oil]; ok && v > 0 && !math.IsInf(v, 0) {
		return v
	}
	return 100
}

func logActivity(err error, what string, user int64) {
	if err != nil {
		log.Printf("%s失败 userid=%d: %v", what, user, err)
	}
}
