package main

import (
	"database/sql"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"sort"
	"strings"
	"time"
)

//go:embed retired_baits.json
var retiredBaits []byte

type baitStack struct {
	id         int64
	guid       []byte
	kind, meta string
	count      int64
}

// These are the original save's optional provenance tables. Older and fresh
// Go databases may have none of them. Compare metadata before combining stock.
var baitMetaColumns = map[string]string{"item_parts": "parts", "item_strength": "kg", "item_maker": "name", "item_leader_mat": "mats", "item_flag": "favorite"}

func (s *service) prepareBaits(tx *sql.Tx, user int64, bait string) error {
	// Template bait the starter backpack never lists (the default rod's
	// worm, already gone from the listing) is retired as the reference
	// does: recorded as used up and discarded, without a stock row.
	var retired [][3]any
	if err := json.Unmarshal(retiredBaits, &retired); err != nil {
		return err
	}
	for _, r := range retired {
		g, _ := hex.DecodeString(r[0].(string))
		res, err := tx.Exec("INSERT OR IGNORE INTO inventory_template_baits VALUES(?,?)", user, g)
		if err != nil {
			return err
		}
		if n, err := res.RowsAffected(); err != nil || n == 0 {
			if err != nil {
				return err
			}
			continue
		}
		if _, err = tx.Exec("INSERT OR REPLACE INTO template_count VALUES(?,?,0)", user, g); err != nil {
			return err
		}
		if _, err = tx.Exec("INSERT OR IGNORE INTO discarded VALUES(?,?,?)", user, g, time.Now().Unix()); err != nil {
			return err
		}
	}
	for _, t := range s.catalog.backpack.Starter["worm_01"] {
		if !t.AfterOwned {
			continue
		}
		g := t.Raw[t.GUID : t.GUID+16]
		res, err := tx.Exec("INSERT OR IGNORE INTO inventory_template_baits VALUES(?,?)", user, g)
		if err != nil {
			return err
		}
		n, err := res.RowsAffected()
		if err != nil {
			return err
		}
		if n == 0 {
			continue
		}
		id := t.ID
		if id == "worm_01" {
			id = bait
		}
		_, err = tx.Exec(`INSERT INTO inventory(userid,guid,item_id,price,count,bought_at)
    SELECT ?,?,?,0,n,? FROM (SELECT coalesce((SELECT count FROM template_count WHERE userid=? AND guid=?),?) AS n)
    WHERE n>0 AND NOT EXISTS(SELECT 1 FROM discarded WHERE userid=? AND guid=?) AND NOT EXISTS(SELECT 1 FROM inventory WHERE userid=? AND guid=?)`, user, g, id, time.Now().Unix(), user, g, le.Uint32(t.Raw[t.Count:]), user, g, user, g)
		if err != nil {
			return err
		}
		if _, err = tx.Exec("INSERT OR IGNORE INTO discarded VALUES(?,?,?)", user, g, time.Now().Unix()); err != nil {
			return err
		}
		if _, err = tx.Exec("INSERT OR REPLACE INTO template_count VALUES(?,?,0)", user, g); err != nil {
			return err
		}
	}
	tables, err := tx.Query("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
	if err != nil {
		return err
	}
	defer tables.Close()
	var meta, metaTables []string
	rent := ""
	for tables.Next() {
		var t string
		if err = tables.Scan(&t); err != nil {
			return err
		}
		if col, ok := baitMetaColumns[t]; ok {
			meta = append(meta, "(SELECT "+col+" FROM "+t+" WHERE userid=i.userid AND guid=i.guid)")
			metaTables = append(metaTables, t)
		}
		if t == "fishing_tour_assets" {
			rent = " AND NOT EXISTS(SELECT 1 FROM fishing_tour_assets WHERE userid=i.userid AND asset_guid=i.guid)"
		}
	}
	if err = tables.Err(); err != nil {
		return err
	}
	mounted, err := mountedGUIDs(tx, user)
	if err != nil {
		return err
	}
	rows, err := tx.Query("SELECT id,guid,item_id,count,json_array("+strings.Join(meta, ",")+") FROM inventory i WHERE userid=? AND used_at=0 AND count>0"+rent+" ORDER BY count DESC,id", user)
	if err != nil {
		return err
	}
	defer rows.Close()
	var stacks []baitStack
	for rows.Next() {
		var r baitStack
		if err = rows.Scan(&r.id, &r.guid, &r.kind, &r.count, &r.meta); err != nil {
			return err
		}
		if t := s.catalog.backpack.Factory[r.kind]; t != nil && t.Bait {
			stacks = append(stacks, r)
		}
	}
	if err = rows.Err(); err != nil {
		return err
	}
	// Keep the attached instance on its hook. Spare units retain source metadata.
	for i := range stacks {
		r := &stacks[i]
		if !mounted[string(r.guid)] || r.count < 2 {
			continue
		}
		spare := randomBytes(16)
		res, err := tx.Exec(`INSERT INTO inventory(userid,guid,item_id,count,price,bought_at) SELECT userid,?,item_id,count-1,price,bought_at FROM inventory WHERE id=?`, spare, r.id)
		if err != nil {
			return err
		}
		newID, err := res.LastInsertId()
		if err != nil {
			return err
		}
		for _, t := range metaTables {
			col := baitMetaColumns[t]
			if _, err = tx.Exec("INSERT INTO "+t+"(userid,guid,"+col+") SELECT userid,?,"+col+" FROM "+t+" WHERE userid=? AND guid=?", spare, user, r.guid); err != nil {
				return err
			}
		}
		if _, err = tx.Exec("UPDATE inventory SET count=1 WHERE id=?", r.id); err != nil {
			return err
		}
		stacks = append(stacks, baitStack{newID, spare, r.kind, r.meta, r.count - 1})
	}
	type group struct{ kind, meta string }
	sort.SliceStable(stacks, func(i, j int) bool {
		if stacks[i].count == stacks[j].count {
			return stacks[i].id < stacks[j].id
		}
		return stacks[i].count > stacks[j].count
	})
	targets := map[group]*baitStack{}
	for i := range stacks {
		r := &stacks[i]
		if mounted[string(r.guid)] {
			continue
		}
		key := group{r.kind, r.meta}
		dst := targets[key]
		if dst == nil {
			targets[key] = r
			continue
		}
		if dst.count > math.MaxInt32-r.count {
			return errors.New("鱼饵总数超过可用范围。")
		}
		dst.count += r.count
		if _, err = tx.Exec("UPDATE inventory SET count=? WHERE id=?", dst.count, dst.id); err != nil {
			return err
		}
		if _, err = tx.Exec("DELETE FROM inventory WHERE id=?", r.id); err != nil {
			return err
		}
		if _, err = tx.Exec("INSERT OR REPLACE INTO inventory_merges VALUES(?,?,?)", user, r.guid, dst.guid); err != nil {
			return err
		}
		if _, err = tx.Exec("UPDATE inventory_merges SET target=? WHERE userid=? AND target=?", dst.guid, user, r.guid); err != nil {
			return err
		}
		for _, t := range metaTables {
			if _, err = tx.Exec("DELETE FROM "+t+" WHERE userid=? AND guid=?", user, r.guid); err != nil {
				return err
			}
		}
	}
	return nil
}

func mountedGUIDs(tx *sql.Tx, user int64) (map[string]bool, error) {
	rows, err := tx.Query(`SELECT json_extract(c.value,'$[1]') FROM rod_rigs r,json_each(r.comps) c WHERE r.userid=? AND json_valid(r.comps)
 UNION SELECT json_extract(extra,'$.line') FROM rod_rigs WHERE userid=? AND json_valid(extra)
 UNION SELECT json_extract(extra,'$.reel') FROM rod_rigs WHERE userid=? AND json_valid(extra)`, user, user, user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]bool{}
	for rows.Next() {
		var g sql.NullString
		if err = rows.Scan(&g); err != nil {
			return nil, err
		}
		if b := guidFromHex(g.String); b != nil {
			out[string(b)] = true
		}
	}
	return out, rows.Err()
}
