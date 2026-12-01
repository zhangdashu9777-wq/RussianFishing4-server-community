package main

import (
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

// Species milestones: the grade they count and the statuette thresholds.
var speciesMilestones = []struct {
	grade      int
	prefix     string
	thresholds []int
}{
	{3, "statuette_fisherman_", []int{3, 5, 10, 15, 30, 50, 75, 100}},
	{4, "statuette_supertrophy_", []int{1, 3, 5, 7, 10, 15, 20, 30, 50}},
}

type trophyCatalog struct {
	place   string
	species []string
}

var awardData struct {
	once   sync.Once
	err    error
	tables []trophyCatalog
	known  map[string]bool
}

func loadAwardData(dir string) error {
	awardData.once.Do(func() {
		raw, err := os.ReadFile(filepath.Join(dir, "trophy_table_defs.json"))
		if err != nil {
			awardData.err = err
			return
		}
		var doc struct{ Tables json.RawMessage }
		if err = json.Unmarshal(raw, &doc); err == nil {
			var places []orderedEntry
			if places, err = orderedRaw(doc.Tables); err == nil {
				for _, p := range places {
					var species []string
					if err = json.Unmarshal(p.raw, &species); err != nil {
						break
					}
					awardData.tables = append(awardData.tables, trophyCatalog{p.key, species})
				}
			}
		}
		if err != nil {
			awardData.err = err
			return
		}
		var defs map[string][]int64
		if raw, err = os.ReadFile(filepath.Join(dir, "item_defs.json")); err == nil {
			err = json.Unmarshal(raw, &defs)
		}
		if err != nil {
			awardData.err = err
			return
		}
		awardData.known = map[string]bool{}
		for sid, d := range defs {
			if len(d) > 1 && d[1] == 72 {
				awardData.known[sid] = true
			}
		}
	})
	return awardData.err
}

// syncProfileAwards is profileawards.sync inside the catch transaction:
// owned award items, completed waterbody trophy tables, species milestones
// and the qualification total cup.
func (s *service) syncProfileAwards(tx *sql.Tx, user int64) error {
	dir := filepath.Dir(s.catalog.dir)
	if err := loadAwardData(dir); err != nil {
		return err
	}
	if err := s.syncInventoryAwards(tx, user); err != nil {
		return err
	}
	for _, t := range awardData.tables {
		item := "trophy_" + t.place
		if len(t.species) == 0 || !awardData.known[item] {
			continue
		}
		needed := map[string]bool{}
		for _, sid := range t.species {
			needed[strings.ReplaceAll(sid, ".", "_")] = true
		}
		rows, err := tx.Query(`SELECT species,MIN(caught_at) FROM catch_history WHERE userid=? AND place=? AND grade IN (3,4)
            GROUP BY species`, user, t.place)
		if err != nil {
			return err
		}
		caught := map[string]sql.NullFloat64{}
		for rows.Next() {
			var sid string
			var first sql.NullFloat64
			if err := rows.Scan(&sid, &first); err != nil {
				rows.Close()
				return err
			}
			caught[sid] = first
		}
		rows.Close()
		complete, dated, latest := true, true, 0.0
		for sid := range needed {
			first, ok := caught[sid]
			if !ok {
				complete = false
				break
			}
			if !first.Valid || first.Float64 <= 0 {
				dated = false
			} else {
				latest = max(latest, first.Float64)
			}
		}
		if !complete {
			continue
		}
		var undated int
		for sid := range needed {
			var n int
			if err := tx.QueryRow("SELECT count(*) FROM catch_history WHERE userid=? AND place=? AND grade IN (3,4) AND caught_at IS NULL AND species=?",
				user, t.place, sid).Scan(&n); err != nil {
				return err
			}
			undated += n
		}
		var at any
		if dated && undated == 0 {
			at = latest
		}
		if err := grantProfileAward(tx, user, "trophy:"+t.place, item, at, "trophy_table"); err != nil {
			return err
		}
	}
	for _, m := range speciesMilestones {
		rows, err := tx.Query(`SELECT MIN(CASE WHEN caught_at>0 THEN caught_at END) AS first_at FROM catch_history
            WHERE userid=? AND grade BETWEEN ? AND 4 GROUP BY replace(species,'.','_') ORDER BY first_at`, user, m.grade)
		if err != nil {
			return err
		}
		var firsts []sql.NullFloat64
		for rows.Next() {
			var f sql.NullFloat64
			if err := rows.Scan(&f); err != nil {
				rows.Close()
				return err
			}
			firsts = append(firsts, f)
		}
		rows.Close()
		dated := true
		for _, f := range firsts {
			dated = dated && f.Valid
		}
		for _, n := range m.thresholds {
			if n > len(firsts) {
				break
			}
			item := fmt.Sprintf("%s%d", m.prefix, n)
			if !awardData.known[item] {
				continue
			}
			var at any
			if dated {
				at = firsts[n-1].Float64
			}
			if err := grantProfileAward(tx, user, "milestone:"+item, item, at, "species_milestone"); err != nil {
				return err
			}
		}
	}
	q := &qualTables
	if err := q.load(dir); err != nil {
		return err
	}
	return q.syncTotal(tx, user)
}

// syncInventoryAwards records award items this account owns as profile awards.
func (s *service) syncInventoryAwards(tx *sql.Tx, user int64) error {
	rows, err := tx.Query(`SELECT i.guid,i.item_id,i.bought_at FROM inventory i WHERE i.userid=? AND i.count>0 AND NOT EXISTS
        (SELECT 1 FROM discarded d WHERE d.userid=i.userid AND d.guid=i.guid) ORDER BY i.bought_at,i.id`, user)
	if err != nil {
		return err
	}
	type owned struct {
		guid []byte
		sid  string
		at   sql.NullInt64
	}
	var list []owned
	for rows.Next() {
		var o owned
		if err := rows.Scan(&o.guid, &o.sid, &o.at); err != nil {
			rows.Close()
			return err
		}
		list = append(list, o)
	}
	rows.Close()
	for _, o := range list {
		if !awardData.known[o.sid] || len(o.guid) != 16 {
			continue
		}
		switch {
		case o.sid == "weekly_medal_1", o.sid == "ann_rec_1", o.sid == "ann_rec_2", o.sid == "ann_rec_3", strings.HasPrefix(o.sid, "qual_"):
			var earned int
			if err := tx.QueryRow("SELECT count(*) FROM profile_awards WHERE userid=? AND item_id=? AND source IN ('ranking','qualification')",
				user, o.sid).Scan(&earned); err != nil {
				return err
			}
			if earned > 0 {
				continue
			}
		}
		key := "inventory:" + hex.EncodeToString(o.guid)
		if rest, ok := strings.CutPrefix(o.sid, "trophy_"); ok {
			key = "trophy:" + rest
		}
		if strings.HasPrefix(o.sid, "statuette_fisherman_") || strings.HasPrefix(o.sid, "statuette_supertrophy_") {
			previous := key
			key = "milestone:" + o.sid
			if _, err := tx.Exec("UPDATE OR IGNORE profile_awards SET award_key=? WHERE userid=? AND award_key=?", key, user, previous); err != nil {
				return err
			}
		}
		var at any
		if o.at.Valid && o.at.Int64 > 0 {
			at = o.at.Int64
		}
		if _, err := tx.Exec(`INSERT OR IGNORE INTO profile_awards(userid,award_key,guid,item_id,awarded_at,source) VALUES(?,?,?,?,?,'inventory')`,
			user, key, o.guid, o.sid, at); err != nil {
			return err
		}
	}
	return nil
}
