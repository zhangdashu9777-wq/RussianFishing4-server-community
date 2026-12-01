package main

import (
	"encoding/json"
	"errors"
	"math/big"
	"os"
	"path/filepath"
	"sort"
	"sync"
)

// Experience rules (data/experience_rules.json), evaluated with exact
// decimals like the baseline's experience module.
type xpRules struct {
	Mode      string             `json:"mode"`
	Formula   string             `json:"formula_source"`
	Threshold string             `json:"threshold_source"`
	Equipment map[string]decimal `json:"equipment_multipliers"`
	Premium   decimal            `json:"premium_multiplier"`
	Happy     decimal            `json:"happy_hour_multiplier"`
	Catch     *decimal           `json:"catch_xp_multiplier"`
	Price     struct {
		Ordinary  json.Number `json:"ordinary_xp_per_silver"`
		Rare      json.Number `json:"rare_xp_per_silver"`
		Rarities  []string    `json:"rare_rarities"`
		Trophy    decimal     `json:"trophy_multiplier"`
		Super     decimal     `json:"super_extra_multiplier"`
		HighValue *struct {
			Threshold decimal     `json:"threshold_silver"`
			Rate      json.Number `json:"xp_per_silver"`
		} `json:"high_value"`
	} `json:"price_xp"`
	Scaling *struct {
		After  int64   `json:"after_level"`
		Factor decimal `json:"factor"`
	} `json:"level_threshold_scaling"`
	Levels []struct {
		Level int64   `json:"level"`
		Total decimal `json:"total_xp"`
	} `json:"level_thresholds"`
	totals []int64
}

type xpData struct {
	dir   string
	mu    sync.Mutex
	stamp fileStamp
	rules *xpRules
}

var half = big.NewRat(1, 2)

// roundHalfUp rounds a nonnegative rational to the nearest integer, ties up.
func roundHalfUp(r *big.Rat) *big.Int {
	v := new(big.Rat).Add(r, half)
	return new(big.Int).Quo(v.Num(), v.Denom())
}

func (d *xpData) load() (*xpRules, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	path := filepath.Join(d.dir, "experience_rules.json")
	fi, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	stamp := fileStamp{"experience_rules.json", fi.Size(), fi.ModTime().UnixNano()}
	if d.rules != nil && d.stamp == stamp {
		return d.rules, nil
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var r xpRules
	if err = json.Unmarshal(raw, &r); err != nil {
		return nil, err
	}
	if r.Mode != "price_weight" || len(r.Levels) == 0 || r.Levels[0].Level != 1 || r.Levels[0].Total.Sign() != 0 ||
		r.Premium.Rat == nil || r.Happy.Rat == nil || r.Price.Ordinary == "" || r.Price.Rare == "" ||
		r.Price.Trophy.Rat == nil || r.Price.Super.Rat == nil {
		return nil, errors.New("unsupported experience rules")
	}
	// level_threshold_scaling multiplies each level's increment after the
	// given level; cumulative totals are rounded half up.
	previous, total := new(big.Rat), new(big.Rat)
	for i, row := range r.Levels {
		if row.Level != int64(i+1) {
			return nil, errors.New("level thresholds must be contiguous")
		}
		delta := new(big.Rat).Sub(row.Total.Rat, previous)
		previous = row.Total.Rat
		if r.Scaling != nil && row.Level > r.Scaling.After {
			delta.Mul(delta, r.Scaling.Factor.Rat)
		}
		total.Add(total, delta)
		v := row.Total.Rat
		if r.Scaling != nil {
			v = new(big.Rat).SetInt(roundHalfUp(total))
		}
		if !v.IsInt() || len(r.totals) > 0 && v.Num().Int64() <= r.totals[len(r.totals)-1] {
			return nil, errors.New("level thresholds must strictly increase")
		}
		r.totals = append(r.totals, v.Num().Int64())
	}
	d.rules, d.stamp = &r, stamp
	return &r, nil
}

type levelProgress struct {
	total, level    int64
	start, next     *int64
	progress        *float64
	thresholdSource string
}

// experience.level_progress: never demote a saved level.
func (r *xpRules) progress(total, current int64) levelProgress {
	earned := int64(sort.Search(len(r.totals), func(i int) bool { return r.totals[i] > total }))
	p := levelProgress{total: total, level: max(current, earned), thresholdSource: r.Threshold}
	if p.thresholdSource == "" {
		p.thresholdSource = "local_estimate"
	}
	if p.level <= int64(len(r.totals)) {
		v := r.totals[p.level-1]
		p.start = &v
	}
	if p.level < int64(len(r.totals)) {
		v := r.totals[p.level]
		p.next = &v
	}
	if p.start != nil && p.next != nil {
		f := min(1, max(0, float64(total-*p.start)/float64(*p.next-*p.start)))
		p.progress = &f
	}
	return p
}
