package main

import (
	"database/sql"
	"errors"
	"math"
	"path/filepath"
	"sort"
)

// Map travel (rf4server.travel): 3/33 buys a house, 3/37 permanent access.
// Prices come from data/travel_rules.json, never from the client quote.

type travelRules struct {
	Maps map[string]struct {
		HouseID       *string `json:"house_id"`
		PermanentGold *int64  `json:"permanent_gold"`
	}
	Houses map[string]struct {
		Place    string `json:"place"`
		Silver   *int64 `json:"silver_cents"`
		Gold     *int64 `json:"gold"`
		GoldSale *int64 `json:"gold_sale"`
	}
}

func (s *service) travelRules() (*travelRules, error) {
	r := &travelRules{}
	var head struct {
		Schema int `json:"schema_version"`
	}
	dir := filepath.Dir(s.catalog.dir)
	if err := readJSON(dir, "travel_rules.json", &head); err != nil {
		return r, nil // no rules file: nothing is for sale
	}
	if head.Schema != 1 {
		return nil, errors.New("unsupported travel rules schema")
	}
	return r, readJSON(dir, "travel_rules.json", r)
}

// houseFor is house_id_for_place: the map's house, or its only house.
func (r *travelRules) houseFor(place string) string {
	if m, ok := r.Maps[place]; ok && m.HouseID != nil && *m.HouseID != "" {
		if h, ok := r.Houses[*m.HouseID]; ok && h.Place == place {
			return *m.HouseID
		}
		return ""
	}
	var found []string
	for id, h := range r.Houses {
		if h.Place == place {
			found = append(found, id)
		}
	}
	if len(found) == 1 {
		return found[0]
	}
	return ""
}

func validPrice(p *int64) bool { return p != nil && *p >= 0 && *p <= math.MaxInt64 }

// purchaseTravel is travel.process_purchase and state.purchase: 3/37 is
// (place, packet 1, gold price), 3/33 is (house, price, gold?). A right
// already owned is not charged twice.
func (s *service) purchaseTravel(tx *sql.Tx, user int64, sub byte, args []byte) (charged bool, err error) {
	invalid := errors.New("地图或房屋购买参数无效。")
	rules, err := s.travelRules()
	if err != nil {
		return false, err
	}
	params := typedArgs(args)
	if len(params) != 3 {
		return false, invalid
	}
	var place, kind, column string
	var price *int64
	var quote int64
	switch sub {
	case 37:
		p, ok1 := params[0].(string)
		packet, ok2 := params[1].(int32)
		q, ok3 := params[2].(int64)
		if !ok1 || !ok2 || !ok3 {
			return false, invalid
		}
		if packet != 1 {
			return false, errors.New("此访问套餐暂不支持购买。")
		}
		m, ok := rules.Maps[p]
		if !ok {
			return false, invalid
		}
		place, kind, column, price, quote = p, "permanent", "gold", m.PermanentGold, q
	case 33:
		house, ok1 := params[0].(string)
		q, ok2 := params[1].(int64)
		gold, ok3 := params[2].(bool)
		if !ok1 || !ok2 || !ok3 {
			return false, invalid
		}
		h, ok := rules.Houses[house]
		if _, mapped := rules.Maps[h.Place]; !ok || !mapped || rules.houseFor(h.Place) != house {
			return false, invalid
		}
		place, kind, column, quote = h.Place, "house", "money", q
		price = h.Silver
		if gold {
			column, price = "gold", h.GoldSale
			if price == nil {
				price = h.Gold
			}
		}
	default:
		return false, invalid
	}
	if !validPrice(price) {
		return false, errors.New("此购买方式尚未配置有效价格。")
	}
	if quote != *price {
		return false, errors.New("价格已变化，请重新打开购买窗口。")
	}
	var owned bool
	if err = tx.QueryRow("SELECT EXISTS(SELECT 1 FROM travel_ownership WHERE userid=? AND place=? AND kind=?)", user, place, kind).Scan(&owned); err != nil || owned {
		return false, err
	}
	var balance int64
	if err = tx.QueryRow("SELECT "+column+" FROM accounts WHERE userid=?", user).Scan(&balance); err != nil {
		return false, err
	}
	if balance < *price {
		return false, errors.New("余额不足，无法完成购买。")
	}
	if *price > 0 {
		if _, err = tx.Exec("UPDATE accounts SET "+column+"="+column+"-? WHERE userid=?", *price, user); err != nil {
			return false, err
		}
	}
	_, err = tx.Exec("INSERT INTO travel_ownership(userid,place,kind,currency,price,purchased_at) VALUES(?,?,?,?,?,?)",
		user, place, kind, column, *price, stateNow().Unix())
	return *price > 0, err
}

func stringArray(values []string) []byte {
	b := le.AppendUint16([]byte{4}, uint16(len(values)))
	for _, v := range values {
		b = append(le.AppendUint32(b, uint32(len(v))), v...)
	}
	return b
}

// profileOwnership fills profile 307's account arrays: the houses and the
// permanently accessible places (plus running tours' places), and the tour
// entitlements (1506) whose start is the client's game clock + 3.
func (s *service) profileOwnership(tx *sql.Tx, user int64, b []byte, houses, owned, tours [2]int) ([]byte, error) {
	rules, err := s.travelRules()
	if err != nil {
		return nil, err
	}
	rows, err := tx.Query("SELECT place,kind FROM travel_ownership WHERE userid=? ORDER BY place,kind", user)
	if err != nil {
		return nil, err
	}
	permanent, houseSet := map[string]bool{}, map[string]bool{}
	for rows.Next() {
		var place, kind string
		if err = rows.Scan(&place, &kind); err != nil {
			rows.Close()
			return nil, err
		}
		if kind == "permanent" {
			permanent[place] = true
		} else if id := rules.houseFor(place); id != "" {
			houseSet[id] = true
		}
	}
	rows.Close()
	list, err := tourEntitlements(tx, user, true)
	if err != nil {
		return nil, err
	}
	var online int64
	if err = tx.QueryRow("SELECT online_seconds FROM player_activity WHERE userid=?", user).Scan(&online); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	clock := uint32(min(max(online*24/60, 0), math.MaxInt32))
	entries := le.AppendUint16([]byte{3, 3, '1', '8', '1'}, uint16(len(list)))
	for _, v := range list {
		if v.available() {
			permanent[v.place] = true // a tour includes its water's access
		}
		e := append(append(object(1506), byte(len(v.place))), v.place...)
		e = le.AppendUint32(e, uint32(v.purchases))
		e = le.AppendUint32(e, uint32(v.remaining))
		start := uint32(0)
		if v.active() {
			e, start = append(e, 1), clock+3
		} else {
			e = append(e, 0)
		}
		entries = append(entries, le.AppendUint32(e, start)...)
	}
	keys := func(m map[string]bool) []string {
		out := make([]string, 0, len(m))
		for k := range m {
			out = append(out, k)
		}
		sort.Strings(out)
		return out
	}
	// Highest span first, so the earlier spans keep their offsets.
	out := append([]byte(nil), b...)
	for _, part := range []struct {
		span [2]int
		data []byte
	}{{tours, entries}, {owned, stringArray(keys(permanent))}, {houses, stringArray(keys(houseSet))}} {
		out = append(append(append([]byte(nil), out[:part.span[0]]...), part.data...), out[part.span[1]:]...)
	}
	return out, nil
}
