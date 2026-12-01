package main

import (
	"database/sql"
	"errors"
	"math"
	"sort"
	"strconv"
)

// Fishing skill categories a catch advances, and their rig-type fallbacks
// when the rod's prefix names no style (skills.fishing_skill_bonus).
var catchSkillStyles = []struct {
	style    string
	category int
	rigs     map[int]bool
}{
	{"float", 1, intSet(1, 2, 3, 4, 19, 20, 21, 30, 31)},
	{"spin", 2, intSet(5, 6, 7, 8, 9, 11, 19, 20, 22, 35)},
	{"bottom", 3, intSet(10, 12, 13, 14, 15, 16, 17, 18, 23, 24, 25, 26, 27, 28, 29, 32, 34)},
	{"sea", 11, intSet(50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60)},
}

const (
	catchSkillGain   = 0.1
	catchSkillMaxPct = 200.0
)

func intSet(v ...int) map[int]bool {
	m := make(map[int]bool, len(v))
	for _, n := range v {
		m[n] = true
	}
	return m
}

// catchSkillCategories: a known rod style selects its one category; an
// unknown rod falls back to every style whose rig types include this rig.
func catchSkillCategories(rodID string, rigKind int) []int {
	style := rodFishingStyle(rodID)
	var out []int
	for _, c := range catchSkillStyles {
		if style == c.style || style == "" && c.rigs[rigKind] {
			out = append(out, c.category)
		}
	}
	return out
}

func primarySkillCategory(rodID string) int {
	for _, c := range catchSkillStyles {
		if c.style == rodFishingStyle(rodID) {
			return c.category
		}
	}
	return -1
}

type skillChange struct {
	category            int
	before, after, gain float64
	unlocks             []int
}

// pyRound10 is Python round(x, 10).
func pyRound10(x float64) float64 {
	v, _ := strconv.ParseFloat(strconv.FormatFloat(x, 'f', 10, 64), 64)
	return v
}

func floatOf(v any) float64 {
	switch x := v.(type) {
	case pyFloat:
		return float64(x)
	case float64:
		return x
	case int:
		return float64(x)
	case int64:
		return float64(x)
	}
	return 1
}

// awardCatchSkills is skills.award_catch_in_transaction for a new award:
// each category gains 0.1 percentage points times the premium and happy-hour
// multipliers, capped at 200, and reports the skills whose unlock threshold
// it crossed. The receipt makes a replayed fish award nothing.
func (s *service) awardCatchSkills(tx *sql.Tx, user int64, guid []byte, categories []int, multiplier float64) ([]skillChange, error) {
	if !(multiplier > 0) || math.IsInf(multiplier, 0) {
		return nil, errors.New("skill progress multiplier must be positive")
	}
	var old string
	err := tx.QueryRow("SELECT changes_json FROM catch_skill_awards WHERE userid=? AND guid=?", user, guid).Scan(&old)
	if err == nil {
		return nil, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	var changes []skillChange
	var rows []any
	for _, category := range categories {
		before := 0.0
		err := tx.QueryRow("SELECT progress FROM skill_state WHERE userid=? AND category=?", user, category).Scan(&before)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return nil, err
		}
		if math.IsNaN(before) || before < 0 || before > catchSkillMaxPct {
			return nil, errors.New("invalid saved fishing skill progress")
		}
		after := pyRound10(min(catchSkillMaxPct, before+catchSkillGain*multiplier))
		c := skillChange{category: category, before: before, after: after, gain: pyRound10(after - before)}
		for _, g := range s.catalog.skills.Categories {
			if g.ID != category {
				continue
			}
			for _, sk := range g.Skills {
				if before < sk.Threshold && sk.Threshold <= after {
					c.unlocks = append(c.unlocks, sk.ID)
				}
			}
		}
		sort.Ints(c.unlocks)
		if _, err = tx.Exec(`INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?)
            ON CONFLICT(userid,category) DO UPDATE SET progress=excluded.progress`, user, category, after); err != nil {
			return nil, err
		}
		unlocks := []any{}
		for _, id := range c.unlocks {
			unlocks = append(unlocks, id)
		}
		rows = append(rows, map[string]any{"after": pyFloat(after), "awarded": true, "before": pyFloat(before),
			"category": category, "gain": pyFloat(c.gain), "unlocks": unlocks})
		changes = append(changes, c)
	}
	if rows == nil {
		rows = []any{}
	}
	_, err = tx.Exec("INSERT INTO catch_skill_awards(userid,guid,changes_json) VALUES(?,?,?)", user, guid, pyJSON(rows))
	return changes, err
}

// catchSkillValues is catchprogress._skill_values: the primary (else first)
// category that gained progress, its gain and every unlocked skill.
func catchSkillValues(changes []skillChange, primary int) (byte, float32, []byte) {
	var chosen *skillChange
	var unlocked []int
	seen := map[int]bool{}
	for i := range changes {
		c := &changes[i]
		if c.gain <= 0 {
			continue
		}
		if chosen == nil || c.category == primary && chosen.category != primary {
			chosen = c
		}
		for _, id := range c.unlocks {
			if !seen[id] {
				seen[id] = true
				unlocked = append(unlocked, id)
			}
		}
	}
	if chosen == nil {
		return 0, 0, []byte{0}
	}
	if len(unlocked) == 0 {
		return byte(chosen.category), float32(chosen.gain), []byte{0}
	}
	sort.Ints(unlocked)
	out := le.AppendUint16([]byte{7, 3, '2', '4', '5'}, uint16(len(unlocked)))
	for _, id := range unlocked {
		out = le.AppendUint32(out, uint32(int32(id)))
	}
	return byte(chosen.category), float32(chosen.gain), out
}
