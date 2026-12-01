package main

import (
	"database/sql"
	"encoding/json"
	"errors"
	"math"
)

// setCondition is wear._set_condition: condition and depreciation take the
// value, and the kind's 0x80 flag marks an exhausted item.
func setCondition(b []byte, at [3]int, value float64) {
	for _, off := range at[:2] {
		if off >= 0 && off+4 <= len(b) {
			le.PutUint32(b[off:], math.Float32bits(float32(value)))
		}
	}
	if off := at[2]; off >= 0 && off+4 <= len(b) {
		kind := le.Uint32(b[off:])
		if value <= 0 {
			kind |= 0x80
		} else {
			kind &^= 0x80
		}
		le.PutUint32(b[off:], kind)
	}
}

// partCondition is wear.cond: 0 when broken, 1 for parts that never wear.
func partCondition(tx *sql.Tx, user int64, owner, part string) (float64, bool, error) {
	var used float64
	var broken bool
	err := tx.QueryRow("SELECT used,broken FROM item_wear WHERE userid=? AND owner_guid=? AND part=?", user, []byte(owner), part).Scan(&used, &broken)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return 0, false, err
	}
	if broken {
		return 0, true, nil
	}
	limit, factor := wearLimit(part)
	if limit <= 0 {
		return 1, false, nil
	}
	return max(0, min(1, 1-used*factor/limit)), false, nil
}

// injectWear is wear.inject on an element built from its template, before
// any rig rewrite: every part shows its saved condition, a rod shows its
// blank and a reel its worst part.
func injectWear(tx *sql.Tx, user int64, i packItem, b []byte, repaired map[string]bool) error {
	assets, err := loadRigAssets()
	if err != nil || i.tpl == nil {
		return err
	}
	w, ok := assets.wearOf(i)
	if !ok {
		return nil
	}
	worst, any := 1.0, false
	for _, p := range w.Parts {
		var part string
		var at [3]int
		if json.Unmarshal(p[0], &part) != nil {
			continue
		}
		for k := range at {
			if json.Unmarshal(p[k+1], &at[k]) != nil {
				at[k] = -1
			}
		}
		value, _, err := partCondition(tx, user, i.guid, part)
		if err != nil {
			return err
		}
		if repaired[part] {
			value = 1
		}
		setCondition(b, at, value)
		worst, any = min(worst, value), true
	}
	switch w.Mode {
	case "rod":
		_, broken, err := partCondition(tx, user, i.guid, "rod.blank")
		if err != nil {
			return err
		}
		value := 1.0
		if broken {
			value = 0
		}
		setCondition(b, w.Root, value)
	case "reel":
		if any {
			setCondition(b, w.Root, worst)
		}
	}
	return nil
}
