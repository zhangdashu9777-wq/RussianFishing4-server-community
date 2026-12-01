package main

import (
	"bytes"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"math/big"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"
)

// Monetary calculations use exact JSON decimals, with one round-half-up at the cent boundary.
type decimal struct{ *big.Rat }

func (d *decimal) UnmarshalJSON(raw []byte) error {
	r, ok := new(big.Rat).SetString(strings.Trim(string(raw), "\""))
	if !ok || r.Sign() < 0 {
		return errors.New("invalid nonnegative price")
	}
	d.Rat = r
	return nil
}

type rates map[string]*decimal
type tariff struct {
	Thresholds rates
	Rates      rates `json:"silver_per_kg"`
	Minimum    int64 `json:"minimum_cents"`
}
type priceRow struct {
	NameCN   string   `json:"name_cn"`
	NameEN   string   `json:"name_en"`
	Valuable *decimal `json:"valuable_kg"`
	Large    *decimal `json:"large_kg"`
	Trophy   *decimal `json:"trophy_kg"`
	Super    *decimal `json:"super_kg"`
	Max      *decimal `json:"max_kg"`
	Price    *decimal `json:"price_per_kg"`
	Rarity   string
}
type economy struct {
	Schema    int `json:"schema_version"`
	Freshness struct {
		Hours    *decimal `json:"after_hours"`
		Discount *decimal `json:"spoiled_multiplier"`
	}
	Fallback struct {
		Other       bool  `json:"allow_other_location"`
		Minimum     int64 `json:"minimum_cents"`
		Multipliers rates
	}
	Places   map[string]map[string]tariff
	Snapshot struct {
		Rates      map[string]map[string]rates
		Thresholds map[string]rates
	} `json:"market_snapshot"`
	prices map[string]map[string]priceRow
	first  map[string]priceRow
}

var tiers = []string{"under", "valuable", "large", "trophy", "super"}

func readEconomy(dir string) (*economy, error) {
	var e economy
	rules, err := os.ReadFile(filepath.Join(dir, "fish_economy_rules.json"))
	if err != nil {
		return nil, err
	}
	if err = json.Unmarshal(rules, &e); err != nil {
		return nil, err
	}
	if e.Schema != 1 || e.Freshness.Hours == nil || e.Freshness.Hours.Sign() <= 0 || e.Freshness.Discount == nil || e.Places == nil || e.Fallback.Minimum < 0 {
		return nil, errors.New("invalid fish economy rules")
	}
	for _, tier := range tiers {
		if e.Fallback.Multipliers[tier] == nil {
			return nil, fmt.Errorf("missing %s multiplier", tier)
		}
	}
	raw, err := os.ReadFile(filepath.Join(dir, "fish_prices.json"))
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	e.first = map[string]priceRow{}
	e.prices = map[string]map[string]priceRow{}
	if raw == nil {
		return &e, nil
	}
	var doc struct{ Places json.RawMessage }
	if err = json.Unmarshal(raw, &doc); err != nil {
		return nil, err
	}
	// The baseline uses the first matching map in file order when a fish is absent locally.
	dec := json.NewDecoder(bytes.NewReader(doc.Places))
	token, err := dec.Token()
	if err != nil || token != json.Delim('{') {
		return nil, errors.New("missing fish price map")
	}
	for dec.More() {
		key, err := dec.Token()
		if err != nil {
			return nil, err
		}
		place, ok := key.(string)
		if !ok {
			return nil, errors.New("invalid map name")
		}
		var rows map[string]priceRow
		if err = dec.Decode(&rows); err != nil {
			return nil, err
		}
		e.prices[place] = rows
		for species, row := range rows {
			if _, ok := e.first[species]; !ok {
				e.first[species] = row
			}
		}
	}
	return &e, nil
}

type fishMarket struct {
	dir    string
	mu     sync.Mutex
	stamps []fileStamp
	rules  *economy
}

func (m *fishMarket) load() (*economy, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	var stamps []fileStamp
	for _, name := range []string{"fish_prices.json", "fish_economy_rules.json"} {
		fi, err := os.Stat(filepath.Join(m.dir, name))
		if err == nil {
			stamps = append(stamps, fileStamp{name, fi.Size(), fi.ModTime().UnixNano()})
		}
	}
	if m.rules != nil && slices.Equal(m.stamps, stamps) {
		return m.rules, nil
	}
	e, err := readEconomy(m.dir)
	if err != nil {
		return nil, err
	}
	m.rules, m.stamps = e, stamps
	return e, nil
}

func (e *economy) quote(place, id string, grams int64, caught, now float64) (int64, bool) {
	hours, _ := e.Freshness.Hours.Float64()
	spoiled := caught > 0 && now-caught > hours*3600
	row, known := e.prices[place][id]
	if !known && e.Fallback.Other {
		row, known = e.first[id]
	}
	tariff, local := e.Places[place][id]
	observed := e.Snapshot.Rates[place][id]
	if grams <= 0 || id == "" || (!known && !local && len(observed) == 0) {
		return 0, spoiled
	}
	kg := big.NewRat(grams, 1000)
	values := []*decimal{row.Valuable, row.Large, row.Trophy, row.Super}
	tier := "under"
	for i, name := range []string{"valuable_kg", "large_kg", "trophy_kg", "super_kg"} {
		threshold := values[i]
		if v, ok := tariff.Thresholds[name]; ok {
			threshold = v
		}
		th := e.Snapshot.Thresholds[id]
		if v, ok := th[name]; ok {
			threshold = v
		}
		if len(th) > 0 && name == "large_kg" && observed["large"] == nil {
			threshold = tariff.Thresholds[name]
		}
		if threshold != nil && kg.Cmp(threshold.Rat) >= 0 {
			tier = tiers[i+1]
		}
	}
	rate := new(big.Rat)
	minimum := int64(0)
	switch {
	case observed[tier] != nil:
		rate.Set(observed[tier].Rat)
	case tariff.Rates[tier] != nil:
		rate.Set(tariff.Rates[tier].Rat)
		minimum = tariff.Minimum
	default:
		if row.Price != nil {
			rate.Set(row.Price.Rat)
		}
		rate.Mul(rate, e.Fallback.Multipliers[tier].Rat)
		minimum = e.Fallback.Minimum
	}
	amount := new(big.Rat).Mul(kg, rate)
	if spoiled {
		amount.Mul(amount, e.Freshness.Discount.Rat)
	}
	amount.Mul(amount, big.NewRat(100, 1))
	if amount.Sign() <= 0 || amount.Cmp(big.NewRat(1<<63-1, 1)) > 0 {
		return 0, spoiled
	}
	amount.Add(amount, big.NewRat(1, 2))
	return max(minimum, new(big.Int).Quo(amount.Num(), amount.Denom()).Int64()), spoiled
}

func marketGUIDs(b []byte) [][]byte {
	if len(b) < 2 {
		return nil
	}
	count := int(b[0])
	b = b[2:]
	var out [][]byte
	for i := 0; i < count; i++ {
		if len(b) < 1 {
			return nil
		}
		marker := b[0]
		b = b[1:]
		switch marker {
		case 0x14:
			if len(b) < 1 || int(b[0])+1 > len(b) {
				return nil
			}
			b = b[1+int(b[0]):]
		case 0x0c:
			if len(b) < 16 {
				return nil
			}
			out = append(out, b[:16])
			b = b[16:]
		case 6:
			if len(b) < 2 {
				return nil
			}
			n := int(le.Uint16(b))
			b = b[2:]
			if n > len(b)/16 || n+len(out) > 65535 {
				return nil
			}
			for j := 0; j < n; j++ {
				out = append(out, b[:16])
				b = b[16:]
			}
		default:
			return nil
		}
	}
	if len(out) > 65535 || (!bytes.Equal(b, []byte{0}) && !bytes.Equal(b, []byte{0, 0})) {
		return nil
	}
	return out
}

func (s *service) marketQuote(user int64, args []byte) ([]byte, error) {
	guids := marketGUIDs(args)
	out := le.AppendUint16([]byte{3, 3, '1', '1', '1'}, uint16(len(guids)))
	if len(guids) == 0 {
		return out, nil
	}
	rules, err := s.catalog.market.load()
	if err != nil {
		return nil, errors.New("鱼市价目不可用。")
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, errors.New("鱼护读取失败。")
	}
	defer tx.Rollback()
	var current string
	err = tx.QueryRow("SELECT place FROM last_place WHERE userid=?", user).Scan(&current)
	if err != nil && err != sql.ErrNoRows {
		return nil, errors.New("水域读取失败。")
	}
	now := float64(time.Now().UnixMilli()) / 1000
	for _, guid := range guids {
		f, err := ownedCatch(tx, user, guid)
		if err != nil && err != sql.ErrNoRows {
			return nil, errors.New("鱼护读取失败。")
		}
		cents, spoiled := f.quote(rules, current, now)
		out = le.AppendUint32(append(out, 1), 302)
		out = append(out, guid...)
		out = le.AppendUint64(out, uint64(cents))
		var flag byte
		if spoiled {
			flag = 1
		}
		out = append(out, flag)
	}
	return out, tx.Commit()
}
