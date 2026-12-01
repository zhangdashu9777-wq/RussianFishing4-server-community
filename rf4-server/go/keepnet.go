package main

import (
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

type keepnetFish struct {
	guid                           []byte
	species, bait, place, resident string
	weight                         int32
	length                         float64
	size                           int
	rarity                         sql.NullInt64
	caught                         float64
}

func catchFiletime(seconds float64) uint64 {
	if !(seconds > 0 && seconds < 253402300800) {
		return 0
	}
	// The reference stores decimal Unix seconds and truncates at 100 ns.
	whole, fraction, _ := strings.Cut(strconv.FormatFloat(seconds, 'f', -1, 64), ".")
	secs, _ := strconv.ParseUint(whole, 10, 64)
	sub, _ := strconv.ParseUint((fraction + "0000000")[:7], 10, 32)
	return 116444736000000000 + secs*10000000 + sub
}

var lastFishRevision atomic.Int64

// fixedRevision pins the modification ticks in comparisons with the baseline.
var fixedRevision uint64

func fishRevision() uint64 {
	if fixedRevision != 0 {
		return fixedRevision
	}
	now := int64(621355968000000000) + time.Now().UnixNano()/100
	for {
		previous := lastFishRevision.Load()
		next := max(now, previous+1)
		if lastFishRevision.CompareAndSwap(previous, next) {
			return uint64(next)
		}
	}
}

type fishWireDefaults struct {
	bait, place string
	nested      [3]uint32
	location    byte
	definition  uint16
}

var keepnetDefaults = fishWireDefaults{"hm_spinner_n1_cop_lq", "level_015_tunguska", [3]uint32{98621, 13, 37}, 17, 366}
var keepDefaults = fishWireDefaults{"worm_01", "level_001_lake", [3]uint32{98482, 6, 16}, 27, 107}

func (e *economy) fishPrice(place, species string) (priceRow, bool) {
	row, ok := e.prices[place][species]
	if !ok {
		row, ok = e.first[species]
	}
	return row, ok
}

func (row priceRow) rarityCode() int64 {
	switch row.Rarity {
	case "稀有":
		return 1
	case "罕见":
		return 2
	}
	return 0
}

func (f keepnetFish) element(e *economy, revision uint64, defaults fishWireDefaults) ([]byte, error) {
	return f.elementIn(e, revision, defaults, nil, 5)
}

// elementIn writes the fish DTO25 inside container, under parent when set.
func (f keepnetFish) elementIn(e *economy, revision uint64, defaults fishWireDefaults, parent []byte, container byte) ([]byte, error) {
	if len(f.guid) != 16 || len(f.species) > 254 || parent != nil && len(parent) != 16 {
		return nil, errors.New("鱼获存档字段无效。")
	}
	rarity := byte(f.rarity.Int64)
	if row, ok := e.fishPrice(f.place, f.species); ok {
		rarity = byte(row.rarityCode())
	}
	// DTO25 uses the defaults of the reference keepnet object when optional
	// text is missing or too long for its one-byte length prefix.
	if len(f.bait) == 0 || len(f.bait) > 254 {
		f.bait = defaults.bait
	}
	if len(f.place) == 0 || len(f.place) > 254 {
		f.place = defaults.place
	}
	stamp := catchFiletime(f.caught)
	b := append(object(25), byte(len(f.species)))
	b = append(b, f.species...)
	b = le.AppendUint32(b, uint32(f.weight))
	b = le.AppendUint32(b, math.Float32bits(float32(f.length)))
	b = append(b, byte(f.size), rarity)
	b = le.AppendUint64(b, stamp)
	// Nested reference object 600 precedes the valuable flag and bait name.
	b = append(b, object(600)...)
	for _, v := range defaults.nested {
		b = le.AppendUint32(b, v)
	}
	valuable := byte(0)
	if f.size >= 2 {
		valuable = 1
	}
	b = append(b, valuable, byte(len(f.bait)))
	b = append(b, f.bait...)
	b = append(b, defaults.location, byte(len(f.place)))
	b = append(b, f.place...)
	b = append(b, 255, 255, 0)
	b = le.AppendUint16(b, defaults.definition)
	b = append(b, 0)
	b = append(b, f.guid...)
	if parent == nil {
		b = append(b, 0, container)
	} else {
		b = append(append(append(b, 1), parent...), container)
	}
	b = le.AppendUint64(b, 0)
	b = le.AppendUint32(b, math.Float32bits(1))
	b = le.AppendUint64(b, revision)
	b = le.AppendUint64(b, stamp)
	return append(b, make([]byte, 12)...), nil
}

func keepnetSetting(name string, fallback uint32) (uint32, error) {
	value, exists := os.LookupEnv(name)
	if !exists {
		return fallback, nil
	}
	n, err := strconv.ParseUint(value, 10, 32)
	return uint32(n), err
}

func keepnetInfo(tx *sql.Tx, user int64) ([]byte, error) {
	var count uint32
	var expiry int64
	err := tx.QueryRow(`SELECT (SELECT count(*) FROM corf WHERE userid=?),coalesce((SELECT premium_until FROM xp_entitlements WHERE userid=?),0)`, user, user).Scan(&count, &expiry)
	if err != nil {
		return nil, err
	}
	name, defaultCap := "RF4_CORF_CAPACITY", uint32(1000)
	if expiry > time.Now().Unix() {
		name, defaultCap = "RF4_CORF_PREMIUM_CAPACITY", 3000
	}
	capacity, err := keepnetSetting(name, defaultCap)
	if err != nil {
		return nil, err
	}
	premium, err := keepnetSetting("RF4_CORF_PREMIUM", capacity)
	if err != nil {
		return nil, err
	}
	b := le.AppendUint32(object(133), count)
	return le.AppendUint32(le.AppendUint32(b, capacity), premium), nil
}

const keepnetOrder = " ORDER BY caught_at DESC,guid ASC"

func keepnetPage(tx *sql.Tx, user int64, offset, limit uint32) ([]byte, error) {
	rows, err := tx.Query("SELECT guid FROM corf WHERE userid=?"+keepnetOrder+" LIMIT ? OFFSET ?", user, limit, offset)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	b := []byte{6, 0, 0}
	for rows.Next() {
		var guid []byte
		if err = rows.Scan(&guid); err != nil {
			return nil, err
		}
		if len(guid) != 16 {
			return nil, errors.New("鱼获标识无效。")
		}
		b = append(b, guid...)
	}
	le.PutUint16(b[1:], uint16((len(b)-3)/16))
	return b, rows.Err()
}

func (s *service) keepnetRead(tx *sql.Tx, user int64, sub byte, offset, limit uint32, requested []string) ([]byte, error) {
	switch sub {
	case 1:
		return keepnetInfo(tx, user)
	case 4:
		return keepnetPage(tx, user, offset, limit)
	}
	query := "SELECT " + fishColumns + " FROM corf WHERE userid=?"
	args := []any{user}
	if len(requested) > 0 {
		// A single bound array also supports selections exceeding SQLite's
		// parameter limit. IN ignores duplicate GUIDs, preserving catch order.
		keys := make([]string, len(requested))
		for i, g := range requested {
			keys[i] = hex.EncodeToString([]byte(g))
		}
		encoded, err := json.Marshal(keys)
		if err != nil {
			return nil, err
		}
		query += " AND guid IN (SELECT unhex(value) FROM json_each(?))"
		args = append(args, string(encoded))
	}
	rows, err := tx.Query(query+keepnetOrder, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var rules *economy
	b := []byte{3, 2, '6', '1', 0, 0}
	n := 0
	for rows.Next() {
		var fish keepnetFish
		if err = fish.scan(rows); err != nil {
			return nil, err
		}
		if rules == nil {
			rules, err = s.catalog.market.load()
			if err != nil {
				return nil, err
			}
		}
		element, err := fish.element(rules, fishRevision(), keepnetDefaults)
		if err != nil {
			return nil, err
		}
		if n >= math.MaxUint16 || len(b)+len(element) > 8*1024*1024-18 {
			return nil, errors.New("请分批读取鱼获详情。")
		}
		b = append(b, element...)
		n++
	}
	le.PutUint16(b[4:], uint16(n))
	return b, rows.Err()
}
