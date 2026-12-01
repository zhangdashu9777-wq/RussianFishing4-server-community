package main

import (
	"bytes"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

// Cafe orders (rf4state.cafe): 20/3 lists a map's ten orders (one blue,
// two star, seven valuable), 20/4 delivers keepnet fish against one and
// replaces it with a fresh order of the same grade.

const cafeSchema = `CREATE TABLE IF NOT EXISTS cafe_orders(userid INTEGER NOT NULL,place TEXT NOT NULL,guid BLOB NOT NULL,species TEXT NOT NULL,
    grade INTEGER NOT NULL,weight_g INTEGER NOT NULL,fish_count INTEGER NOT NULL,reward_cents INTEGER NOT NULL,expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL,PRIMARY KEY(userid,guid));
    CREATE INDEX IF NOT EXISTS idx_cafe_user_place ON cafe_orders(userid,place);`

const (
	cafeValuable  = 2
	cafeTrophy    = 3
	cafeSuper     = 4
	cafeSuperGold = 500 // five gold coins
	cafeTTL       = 7 * 24 * 3600
	cafeOK        = 0
	cafeNoOffer   = 1
	cafeExpired   = 2
	cafeBadFish   = 3
)

var (
	cafePlan  = [][2]int{{cafeSuper, 1}, {cafeTrophy, 2}, {cafeValuable, 7}}
	cafeMult  = map[int]float64{cafeValuable: 15, cafeTrophy: 25, cafeSuper: 35}
	cafeLimit = map[int]float64{cafeValuable: 5, cafeTrophy: 8}
)

// cafeRandom is the order generator's stream (Python's module random).
var cafeRandom = struct {
	sync.Mutex
	r *weekRandom
}{r: newWeekRandom(uint64(time.Now().UnixNano()))}

// cafeSold remembers orders delivered in the last two minutes, so that a
// repeated submission succeeds quietly.
var cafeSold = struct {
	sync.Mutex
	at map[string]int64
}{at: map[string]int64{}}

type cafeOffer struct {
	guid             []byte
	place, species   string
	grade            int
	weight, count    int64
	reward           int64
	expires, created int64
}

// cafeData is the order tables: market IDs and each map's fish.
func (s *service) cafeData() (map[string]string, map[string][]string, error) {
	dir := filepath.Dir(s.catalog.dir)
	var markets struct{ Markets map[string]string }
	if err := readJSON(dir, "cafe_markets.json", &markets); err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, nil, err
	}
	var raw map[string]json.RawMessage
	pools := map[string][]string{}
	if err := readJSON(filepath.Join(dir, "F_DATA"), "map_fish_manual.json", &raw); err == nil {
		for place, v := range raw {
			var info struct{ Fish []json.RawMessage }
			if json.Unmarshal(v, &info) != nil {
				continue
			}
			for _, f := range info.Fish {
				var id struct{ ID any }
				if json.Unmarshal(f, &id) == nil && id.ID != nil && id.ID != "" {
					if sid, ok := id.ID.(string); ok {
						pools[place] = append(pools[place], sid)
					}
				}
			}
		}
	}
	return markets.Markets, pools, nil
}

func ratFloat(d *decimal) float64 {
	if d == nil || d.Rat == nil {
		return 0
	}
	f, _ := d.Float64()
	return f
}

// cafePool is cafe._grade_pool: valuable and star orders skip rare fish
// and large thresholds; any fish with a blue threshold can be ordered blue.
func cafePool(e *economy, pools map[string][]string, place string, grade int) []string {
	var out []string
	for _, sid := range pools[place] {
		row, ok := e.prices[place][sid]
		if !ok || ratFloat(row.Valuable) == 0 || ratFloat(row.Price) == 0 {
			continue
		}
		var need float64
		if grade == cafeSuper {
			if need = ratFloat(row.Super); need == 0 {
				continue
			}
		} else {
			if row.Rarity == "稀有" || row.Rarity == "罕见" {
				continue
			}
			need = ratFloat(row.Valuable)
			if grade == cafeTrophy {
				need = ratFloat(row.Trophy)
			}
			if need == 0 || need > cafeLimit[grade] {
				continue
			}
		}
		if top := ratFloat(row.Max); top != 0 && need > top*0.99 {
			continue
		}
		out = append(out, sid)
	}
	return out
}

// makeCafeOffer is cafe.make_offer; false when the map has no fish for it.
func makeCafeOffer(e *economy, pools map[string][]string, place string, grade int, now int64) (cafeOffer, bool) {
	pool := cafePool(e, pools, place, grade)
	if len(pool) == 0 {
		return cafeOffer{}, false
	}
	cafeRandom.Lock()
	defer cafeRandom.Unlock()
	r := cafeRandom.r
	sid := pool[r.choice(len(pool))]
	row := e.prices[place][sid]
	valuable, trophy, super, top := ratFloat(row.Valuable), ratFloat(row.Trophy), ratFloat(row.Super), ratFloat(row.Max)
	var lo, hi float64
	switch grade {
	case cafeSuper:
		lo = super
		hi = min(super*pyUniform(r, 1, 1.08), orElse(top, super)*0.99)
	case cafeTrophy:
		lo = trophy
		hi = min(trophy*pyUniform(r, 1, 1.10), orElse(super, trophy)*0.99)
	default:
		lo = valuable
		hi = min(valuable*pyUniform(r, 1, 1.20), orElse(trophy, valuable*1.5)*0.99)
	}
	hi = max(hi, lo)
	kg := float64(max(1, int64(math.Ceil(pyUniform(r, lo, hi)*1000-1e-9)))) / 1000
	count := int64(1)
	if grade != cafeSuper {
		count = 1 + int64(r.choice(3))
	}
	reward := int64(cafeSuperGold)
	if grade != cafeSuper {
		perFish := kg * ratFloat(row.Price) * cafeMult[grade]
		reward = max(int64(math.RoundToEven(perFish*100))*count, 100*count)
	}
	return cafeOffer{randomBytes(16), place, sid, grade, max(1, int64(math.RoundToEven(kg*1000))), count, reward, now + cafeTTL, now}, true
}

func orElse(v, fallback float64) float64 {
	if v != 0 {
		return v
	}
	return fallback
}

func insertCafeOffer(tx *sql.Tx, user int64, o cafeOffer) error {
	_, err := tx.Exec(`INSERT OR REPLACE INTO cafe_orders(userid,place,guid,species,grade,weight_g,fish_count,reward_cents,expires_at,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?)`, user, o.place, o.guid, o.species, o.grade, o.weight, o.count, o.reward, o.expires, o.created)
	return err
}

func scanCafeOffer(row interface{ Scan(...any) error }) (cafeOffer, error) {
	var o cafeOffer
	err := row.Scan(&o.guid, &o.place, &o.species, &o.grade, &o.weight, &o.count, &o.reward, &o.expires, &o.created)
	if o.grade == cafeSuper {
		o.reward = cafeSuperGold
	}
	return o, err
}

const cafeColumns = "guid,place,species,grade,weight_g,fish_count,reward_cents,expires_at,created_at"

// cafeRequest is market.parse_request: the market ID and the GUIDs.
func cafeRequest(b []byte) (string, [][]byte) {
	b = bytes.TrimPrefix(b, []byte{3, 3, '5', '2', '4'})
	if len(b) < 2 {
		return "", nil
	}
	n, pos := int(b[0]), 2
	market := ""
	var guids [][]byte
	for range n {
		if pos >= len(b) {
			return "", nil
		}
		tag := b[pos]
		pos++
		switch tag {
		case 0x14:
			if pos >= len(b) || pos+1+int(b[pos]) > len(b) {
				return "", nil
			}
			raw := b[pos+1 : pos+1+int(b[pos])]
			if utf8.Valid(raw) {
				market = string(raw)
			} else {
				market = strings.ToValidUTF8(string(raw), "�")
			}
			pos += 1 + int(b[pos])
		case 0x06:
			if pos+2 > len(b) {
				return "", nil
			}
			cnt := int(le.Uint16(b[pos:]))
			pos += 2
			if pos+16*cnt > len(b) {
				return "", nil
			}
			for range cnt {
				guids = append(guids, bytes.Clone(b[pos:pos+16]))
				pos += 16
			}
		case 0x0c:
			if pos+16 > len(b) {
				return "", nil
			}
			guids = append(guids, bytes.Clone(b[pos:pos+16]))
			pos += 16
		default:
			return "", nil
		}
	}
	if rest := b[pos:]; !bytes.Equal(rest, []byte{0}) && !bytes.Equal(rest, []byte{0, 0}) {
		return "", nil
	}
	return market, guids
}

func cafeBuyReply(cents int64, code byte) []byte {
	return append(le.AppendUint64(object(300), uint64(cents)), code)
}

// cafeCall handles 20/3 (the orders) and 20/4 (a delivery).
func (s *service) cafeCall(user int64, sub byte, args []byte, now time.Time) ([]byte, []serverPush, error) {
	market, guids := cafeRequest(args)
	markets, pools, err := s.cafeData()
	if err != nil {
		return nil, nil, err
	}
	place := markets[market]
	if place == "" {
		_ = s.accounts.db.QueryRow("SELECT place FROM last_place WHERE userid=?", user).Scan(&place)
	}
	if place == "" {
		if sub == 3 {
			return le.AppendUint16([]byte{3, 3, '1', '1', '0'}, 0), nil, nil
		}
		return cafeBuyReply(0, cafeNoOffer), nil, nil
	}
	e, err := s.catalog.market.load()
	if err != nil {
		return nil, nil, err
	}
	stamp := now.Unix()
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	if sub == 3 {
		rows, err := tx.Query("SELECT "+cafeColumns+" FROM cafe_orders WHERE userid=? AND place=?", user, place)
		if err != nil {
			return nil, nil, err
		}
		var alive []cafeOffer
		var expired [][]byte
		for rows.Next() {
			o, err := scanCafeOffer(rows)
			if err != nil {
				rows.Close()
				return nil, nil, err
			}
			if o.expires <= stamp {
				expired = append(expired, o.guid)
			} else {
				alive = append(alive, o)
			}
		}
		rows.Close()
		for _, g := range expired {
			if _, err = tx.Exec("DELETE FROM cafe_orders WHERE userid=? AND guid=?", user, g); err != nil {
				return nil, nil, err
			}
		}
		for _, p := range cafePlan {
			have := 0
			for _, o := range alive {
				if o.grade == p[0] {
					have++
				}
			}
			for range p[1] - have {
				o, ok := makeCafeOffer(e, pools, place, p[0], stamp)
				if !ok {
					continue
				}
				if err = insertCafeOffer(tx, user, o); err != nil {
					return nil, nil, err
				}
				if o.grade == cafeSuper {
					o.reward = cafeSuperGold
				}
				alive = append(alive, o)
			}
		}
		sort.SliceStable(alive, func(i, j int) bool {
			a, b := alive[i], alive[j]
			if a.grade != b.grade {
				return a.grade < b.grade
			}
			if a.created != b.created {
				return a.created < b.created
			}
			return bytes.Compare(a.guid, b.guid) < 0
		})
		out := le.AppendUint16([]byte{3, 3, '1', '1', '0'}, uint16(len(alive)))
		for _, o := range alive {
			el := putStr8(append(object(301), o.guid...), o.place)
			el = le.AppendUint64(el, uint64((o.expires+11644473600)*10_000_000))
			el = putStr8(append(el, 0), o.species)
			el = le.AppendUint32(append(el, byte(o.grade)), math.Float32bits(float32(float64(o.weight)/1000)))
			el = le.AppendUint32(el, uint32(o.count))
			total := o.reward
			if o.grade == cafeSuper {
				total = 0
			}
			out = append(out, le.AppendUint64(el, uint64(total))...)
		}
		return out, nil, tx.Commit()
	}
	if len(guids) == 0 {
		return cafeBuyReply(0, cafeNoOffer), nil, nil
	}
	order, fish := guids[0], guids[1:]
	o, err := scanCafeOffer(tx.QueryRow("SELECT "+cafeColumns+" FROM cafe_orders WHERE userid=? AND guid=? AND place=?", user, order, place))
	if errors.Is(err, sql.ErrNoRows) {
		cafeSold.Lock()
		recent := false
		for g, at := range cafeSold.at {
			if stamp-at >= 120 {
				delete(cafeSold.at, g)
			}
		}
		_, recent = cafeSold.at[string(order)]
		cafeSold.Unlock()
		if recent {
			return cafeBuyReply(0, cafeOK), nil, nil
		}
		return cafeBuyReply(0, cafeNoOffer), nil, nil
	}
	if err != nil {
		return nil, nil, err
	}
	if o.expires <= stamp {
		return cafeBuyReply(0, cafeExpired), nil, nil
	}
	seen := map[string]bool{}
	for _, g := range fish {
		seen[string(g)] = true
	}
	if len(fish) < 1 || int64(len(fish)) > o.count || len(seen) != len(fish) {
		return cafeBuyReply(0, cafeBadFish), nil, nil
	}
	hours := ratFloat(e.Freshness.Hours)
	for _, g := range fish {
		var species string
		var place sql.NullString
		var weight int64
		var caught sql.NullFloat64
		err := tx.QueryRow("SELECT system_id,place,weight_g,caught_at FROM corf WHERE userid=? AND guid=?", user, g).Scan(&species, &place, &weight, &caught)
		if errors.Is(err, sql.ErrNoRows) {
			return cafeBuyReply(0, cafeBadFish), nil, nil
		}
		if err != nil {
			return nil, nil, err
		}
		at := strings.TrimSpace(place.String)
		spoiled := caught.Valid && caught.Float64 > 0 && float64(stamp)-caught.Float64 > hours*3600
		if at != "" && o.place != "" && at != o.place || species != o.species || weight < o.weight || spoiled {
			return cafeBuyReply(0, cafeBadFish), nil, nil
		}
	}
	cents := int64(cafeSuperGold)
	column := "gold"
	if o.grade != cafeSuper {
		column = "money"
		row := e.prices[o.place][o.species]
		perFish := float64(o.weight) / 1000 * ratFloat(row.Price) * cafeMult[o.grade]
		n := int64(len(fish))
		cents = max(int64(math.RoundToEven(perFish*100))*n, 100*n)
	}
	result, err := tx.Exec("UPDATE accounts SET "+column+"="+column+"+? WHERE userid=? AND "+column+"<=?", cents, user, math.MaxInt64-cents)
	if err != nil {
		return nil, nil, err
	}
	if n, _ := result.RowsAffected(); n != 1 {
		return cafeBuyReply(0, cafeBadFish), nil, nil
	}
	for _, g := range fish {
		for _, q := range []string{"DELETE FROM corf WHERE userid=? AND guid=?", "DELETE FROM catch_pending WHERE userid=? AND guid=?"} {
			if _, err = tx.Exec(q, user, g); err != nil {
				return nil, nil, err
			}
		}
	}
	if _, err = tx.Exec("DELETE FROM cafe_orders WHERE userid=? AND guid=?", user, order); err != nil {
		return nil, nil, err
	}
	if next, ok := makeCafeOffer(e, pools, place, o.grade, stamp); ok {
		if err = insertCafeOffer(tx, user, next); err != nil {
			return nil, nil, err
		}
	}
	if _, err = recordActivity(tx, user, "cafe_orders", hex.EncodeToString(order)); err != nil {
		return nil, nil, err
	}
	var money, gold int64
	if err = tx.QueryRow("SELECT money,gold FROM accounts WHERE userid=?", user).Scan(&money, &gold); err != nil {
		return nil, nil, err
	}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	cafeSold.Lock()
	cafeSold.at[string(order)] = stamp
	cafeSold.Unlock()
	pushes := []serverPush{walletPush(money, gold)}
	if profile, err := s.profilePush(user); err == nil {
		pushes = append(pushes, profile)
	}
	pushes = append(pushes, removalPush(fish))
	paid := cents
	if o.grade == cafeSuper {
		paid = 0
	}
	return cafeBuyReply(paid, cafeOK), pushes, nil
}
