package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// 22/5 (stores.sale_payload): the global discount table of DTO560 rows,
// the captured sale list plus each verified house's gold discounts.

var houseStores = []struct {
	store, house, place string
	definition          int64
}{
	{"housestore_003", "level_003_viiveri_lake_house", "level_003_viiveri_lake", 8840},
	{"housestore_012", "level_012_north_sea_house", "level_012_north_sea", 8841},
}

// pyInt is a JSON integer as Python's type(x) is int sees it.
func pyInt(n json.Number) (int64, bool) {
	if n == "" || strings.ContainsAny(string(n), ".eE") {
		return 0, false
	}
	v, err := strconv.ParseInt(string(n), 10, 64)
	return v, err == nil
}

func decodeNumbers(raw []byte, v any) error {
	d := json.NewDecoder(bytes.NewReader(bytes.TrimPrefix(raw, []byte("\xef\xbb\xbf"))))
	d.UseNumber()
	return d.Decode(v)
}

// syncTickets re-sends the boat and quad tickets after 3/18: a map change
// clears the client's "in use" flag, which only a 4/22 restores. Twice,
// around the window in which the rebuilt backpack drops pushes.
func (s *service) syncTickets(rt *rtConn, user int64) {
	rows, err := s.accounts.db.Query("SELECT guid FROM inventory WHERE userid=? AND (item_id LIKE 'ticket\\_boat%' ESCAPE '\\' OR item_id LIKE 'ticket\\_quad%' ESCAPE '\\') ORDER BY id", user)
	if err != nil {
		return
	}
	var guids []string
	for rows.Next() {
		var g []byte
		if rows.Scan(&g) == nil {
			guids = append(guids, string(g))
		}
	}
	rows.Close()
	if len(guids) == 0 {
		return
	}
	for _, wait := range []time.Duration{2500 * time.Millisecond, 2 * time.Second} {
		for k, g := range guids {
			if k > 0 {
				wait = 300 * time.Millisecond
			}
			select {
			case <-rt.done:
				return
			case <-time.After(wait):
			}
			tx, err := s.accounts.db.Begin()
			if err != nil {
				return
			}
			push, err := s.elementsPush(tx, user, []string{g})
			tx.Rollback()
			if err != nil || rt.push(push.main, push.sub, push.payload) != nil {
				return
			}
		}
	}
}

type saleRow struct {
	name   string
	d1, d2 float64
	p1, p2 int64
}

func (s *service) saleTable() ([]byte, error) {
	dir := filepath.Dir(s.catalog.dir)
	raw, err := os.ReadFile(filepath.Join(dir, "store_items.json"))
	if err != nil {
		return nil, err
	}
	var doc struct{ Sale [][]any }
	if err = decodeNumbers(raw, &doc); err != nil {
		return nil, err
	}
	houseIDs := map[string]bool{}
	for _, h := range houseStores {
		houseIDs[h.house] = true
	}
	var rows []saleRow
	num := func(v any) json.Number { n, _ := v.(json.Number); return n }
	for _, r := range doc.Sale {
		if len(r) != 5 {
			return nil, errors.New("商店折扣表格式无效。")
		}
		name, _ := r[0].(string)
		if houseIDs[name] {
			continue
		}
		d1, _ := num(r[1]).Float64()
		p1, _ := num(r[2]).Int64()
		d2, _ := num(r[3]).Float64()
		p2, _ := num(r[4]).Int64()
		rows = append(rows, saleRow{name, d1, d2, p1, p2})
	}
	travel, err := s.travelRules()
	if err != nil {
		return nil, err
	}
	var rules struct{ Houses map[string]map[string]any }
	if raw, err = os.ReadFile(filepath.Join(dir, "travel_rules.json")); err == nil {
		_ = decodeNumbers(raw, &rules)
	}
	for _, h := range houseStores {
		rule, ok := rules.Houses[h.house]
		if !ok || travel.houseFor(h.place) != h.house {
			continue
		}
		storeID, _ := rule["store_id"].(string)
		place, _ := rule["place"].(string)
		if def, ok := pyInt(num(rule["definition_index"])); storeID != h.store || place != h.place || !ok || def != h.definition {
			continue
		}
		positive := func(key string) (int64, bool) {
			v, ok := pyInt(num(rule[key]))
			return v, ok && v > 0
		}
		_, gold := positive("gold")
		_, silver := positive("silver_cents")
		if !gold && !silver {
			continue
		}
		r := saleRow{name: h.house}
		for k, keys := range [][2]string{{"gold_sale", "gold_sale_discount_percent"}, {"gold_premium_sale", "gold_premium_sale_discount_percent"}} {
			price, okP := positive(keys[0])
			n, isNum := rule[keys[1]].(json.Number)
			discount, err := n.Float64()
			if !okP || !isNum || err != nil || !(discount > 0 && discount <= 100) {
				continue
			}
			if k == 0 {
				r.d1, r.p1 = discount, price
			} else {
				r.d2, r.p2 = discount, price
			}
		}
		if r.d1 != 0 || r.p1 != 0 || r.d2 != 0 || r.p2 != 0 {
			rows = append(rows, r)
		}
	}
	out := le.AppendUint16([]byte{3, 3, '1', '4', '9'}, uint16(len(rows)))
	for _, r := range rows {
		if len(r.name) > 254 {
			return nil, errors.New("商店条目 id 过长。")
		}
		out = putStr8(append(out, object(560)...), r.name)
		out = le.AppendUint32(out, math.Float32bits(float32(r.d1)))
		out = le.AppendUint64(out, uint64(r.p1))
		out = le.AppendUint32(out, math.Float32bits(float32(r.d2)))
		out = le.AppendUint64(out, uint64(r.p2))
	}
	return out, nil
}
