package main

import (
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"strings"
	"time"
)

type rigStock struct {
	tx      *sql.Tx
	user    int64
	meta    []string
	rentals bool
}

func loadRigStock(tx *sql.Tx, user int64) (rigStock, error) {
	s := rigStock{tx: tx, user: user}
	rows, err := tx.Query("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
	if err != nil {
		return s, err
	}
	defer rows.Close()
	for rows.Next() {
		var t string
		if err = rows.Scan(&t); err != nil {
			return s, err
		}
		if _, ok := baitMetaColumns[t]; ok {
			s.meta = append(s.meta, t)
		}
		if t == "fishing_tour_assets" {
			s.rentals = true
		}
	}
	return s, rows.Err()
}

var errRevokedRental = errors.New("租借配件已经收回。")

type rentalSource struct {
	grant, root string
	replaceable bool
}

func (s rigStock) rental(g string) (rentalSource, error) {
	var r rentalSource
	if !s.rentals {
		return r, nil
	}
	var revoked sql.NullFloat64
	err := s.tx.QueryRow("SELECT grant_id,root_slot,replaceable,revoked_at FROM fishing_tour_assets WHERE userid=? AND asset_guid=?", s.user, []byte(g)).Scan(&r.grant, &r.root, &r.replaceable, &revoked)
	if err == sql.ErrNoRows {
		return r, nil
	}
	if revoked.Valid {
		return r, errRevokedRental
	}
	return r, err
}
func (s rigStock) split(i packItem) (string, error) {
	g := randomBytes(16)
	src := []byte(i.guid)
	now := time.Now().Unix()
	if i.owned {
		_, err := s.tx.Exec("INSERT INTO inventory(userid,guid,item_id,count,price,bought_at,rig_split_source) SELECT userid,?,item_id,1,price,?,guid FROM inventory WHERE userid=? AND guid=?", g, now, s.user, src)
		if err != nil {
			return "", err
		}
		if _, err = s.tx.Exec("UPDATE inventory SET count=count-1 WHERE userid=? AND guid=?", s.user, src); err != nil {
			return "", err
		}
	} else {
		if _, err := s.tx.Exec("INSERT INTO inventory(userid,guid,item_id,count,price,bought_at,rig_split_source) VALUES(?,?,?,1,0,?,?)", s.user, g, i.tpl.ID, now, src); err != nil {
			return "", err
		}
		if _, err := s.tx.Exec("INSERT OR REPLACE INTO template_count(userid,guid,count) VALUES(?,?,?)", s.user, src, itemUnits(i)-1); err != nil {
			return "", err
		}
	}
	for _, t := range s.meta {
		col := baitMetaColumns[t]
		if _, err := s.tx.Exec("INSERT INTO "+t+"(userid,guid,"+col+") SELECT userid,?,"+col+" FROM "+t+" WHERE userid=? AND guid=?", g, s.user, src); err != nil {
			return "", err
		}
	}
	if s.rentals {
		_, err := s.tx.Exec(`INSERT INTO fishing_tour_assets(userid,place,grant_id,slot,asset_guid,item_id,count,created_at,root_slot,replaceable)
            SELECT userid,place,grant_id,root_slot||'#split:'||?,?,item_id,1,?,root_slot,0 FROM fishing_tour_assets WHERE userid=? AND asset_guid=? AND revoked_at IS NULL`, hex.EncodeToString(g), g, now, s.user, src)
		if err != nil {
			return "", err
		}
	}
	return string(g), nil
}

// A retry can name the original stack even after its free units were merged.
func (s rigStock) splitFrom(child, source string) (bool, error) {
	var matches bool
	err := s.tx.QueryRow(`SELECT EXISTS(SELECT 1 FROM inventory i
		LEFT JOIN inventory_merges m ON m.userid=i.userid AND m.source=i.rig_split_source
		WHERE i.userid=? AND i.guid=? AND coalesce(m.target,i.rig_split_source)=?)`,
		s.user, []byte(child), []byte(source)).Scan(&matches)
	return matches, err
}

func itemUnits(i packItem) int64 {
	if i.count >= 0 {
		return i.count
	}
	if i.tpl.Count < 0 {
		return 1
	}
	return int64(le.Uint32(i.tpl.Raw[i.tpl.Count:]))
}
func (s rigStock) signature(g string) (string, error) {
	var fields []any
	for _, t := range s.meta {
		col := baitMetaColumns[t]
		var value any
		err := s.tx.QueryRow("SELECT "+col+" FROM "+t+" WHERE userid=? AND guid=?", s.user, []byte(g)).Scan(&value)
		if err != nil && err != sql.ErrNoRows {
			return "", err
		}
		if raw, ok := value.(string); ok && (col == "parts" || col == "mats") {
			var v any
			d := json.NewDecoder(strings.NewReader(raw))
			d.UseNumber()
			if d.Decode(&v) == nil {
				value = v
			}
		}
		fields = append(fields, value)
	}
	b, err := json.Marshal(fields)
	return string(b), err
}

// A detached piece merges only with free stock of identical provenance. A
// rented preset keeps its root GUID so tour renewal can still identify it.
func (s rigStock) merge(i packItem, mounted map[string]bool) (string, error) {
	if !i.owned || i.count != 1 || mounted[i.guid] {
		return "", nil
	}
	// Another released unit may already have merged into this one.
	var single bool
	if err := s.tx.QueryRow("SELECT EXISTS(SELECT 1 FROM inventory WHERE userid=? AND guid=? AND count=1)", s.user, []byte(i.guid)).Scan(&single); err != nil || !single {
		return "", err
	}
	rental, err := s.rental(i.guid)
	if err != nil || rental.replaceable {
		return "", err
	}
	signature, err := s.signature(i.guid)
	if err != nil {
		return "", err
	}
	rows, err := s.tx.Query("SELECT guid FROM inventory WHERE userid=? AND item_id=? AND used_at=0 AND guid<>? AND count BETWEEN 1 AND ? ORDER BY id", s.user, i.tpl.ID, []byte(i.guid), math.MaxInt32-1)
	if err != nil {
		return "", err
	}
	defer rows.Close()
	var target []byte
	for rows.Next() {
		var g []byte
		if err = rows.Scan(&g); err != nil {
			return "", err
		}
		if mounted[string(g)] {
			continue
		}
		other, e := s.rental(string(g))
		if e == errRevokedRental {
			continue
		}
		if e != nil {
			return "", e
		}
		if other.grant != rental.grant || other.root != rental.root {
			continue
		}
		sig, e := s.signature(string(g))
		if e != nil {
			return "", e
		}
		if sig == signature {
			target = g
			break
		}
	}
	if err = rows.Err(); err != nil {
		return "", err
	}
	rows.Close()
	if target == nil {
		return "", nil
	}
	from := []byte(i.guid)
	for _, op := range []struct {
		sql  string
		args []any
	}{
		{"UPDATE inventory SET count=count+1 WHERE userid=? AND guid=?", []any{s.user, target}},
		{"DELETE FROM inventory WHERE userid=? AND guid=?", []any{s.user, from}},
		{"INSERT OR REPLACE INTO inventory_merges(userid,source,target) VALUES(?,?,?)", []any{s.user, from, target}},
		{"UPDATE inventory_merges SET target=? WHERE userid=? AND target=?", []any{target, s.user, from}},
	} {
		if _, err = s.tx.Exec(op.sql, op.args...); err != nil {
			return "", err
		}
	}
	for _, t := range s.meta {
		if _, err = s.tx.Exec("DELETE FROM "+t+" WHERE userid=? AND guid=?", s.user, from); err != nil {
			return "", err
		}
	}
	if rental.grant != "" {
		_, err = s.tx.Exec("UPDATE fishing_tour_assets SET revoked_at=? WHERE userid=? AND asset_guid=?", time.Now().Unix(), s.user, from)
	}
	return string(target), err
}
