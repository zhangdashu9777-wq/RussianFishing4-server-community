package main

import (
	"database/sql"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
)

//go:embed skill_bonus.json
var skillBonusData []byte

// skillStyle is one fishing category's skill table (rf4state.skills).
type skillStyle struct {
	Category                               int
	Caps                                   map[string]int
	Prefixes                               []string
	RigTypes                               []int
	Rods, Reels                            map[string][]int
	Rigs                                   map[string]map[string][]int
	Control                                []int
	CastPer, ControlPer, TechPer, CatchPer float64
	RigCastPer                             *float64
}

type skillTables struct {
	Styles                                map[string]skillStyle
	SizeFrom, SizeUntil, SizePer, SizeMax float64
	RareFrom, RarePer, RareMax, RareGain  float64
	DefaultProgress                       float64
}

var loadSkillTables = sync.OnceValues(func() (*skillTables, error) {
	t := &skillTables{}
	return t, json.Unmarshal(skillBonusData, t)
})

// skillBonus is what a rig's fishing skills do to one bite
// (skills.fishing_skill_bonus).
type skillBonus struct {
	size, catch, star, rareWeight, strength, cast float64
	categories                                    []int
}

func (t *skillTables) progressSize(p float64) float64 {
	if p <= t.SizeFrom {
		return 0
	}
	return min(t.SizeMax, (min(p, t.SizeUntil)-t.SizeFrom)*t.SizePer)
}

func (t *skillTables) progressRare(p float64) float64 {
	return min(t.RareMax, max(0, p-t.RareFrom)*t.RarePer)
}

// rigSkillBonus is handlers._skill_bonus: the bonus of a rod's style,
// reel and rig type.
func (s *service) rigSkillBonus(user int64, rod []byte) (*skillBonus, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	rules := s.catalog.castRules()
	r := castReader{tx, user, &rules, s.accounts.classes}
	item, err := r.item(rod)
	if err != nil {
		return nil, err
	}
	rig, err := r.rig(rod, item)
	if err != nil {
		return nil, err
	}
	reel, err := r.item(rig.reel)
	if err != nil {
		return nil, err
	}
	b, err := s.fishingBonus(tx, user, item.ID, reel.ID, rig.kind)
	if err != nil {
		return nil, err
	}
	return b, tx.Commit()
}

// fishingBonus merges the bonus of every category the rod (or, for an
// unknown rod, the rig type) belongs to; nil when none applies.
func (s *service) fishingBonus(tx *sql.Tx, user int64, rodID, reelID string, rigKind int) (*skillBonus, error) {
	t, err := loadSkillTables()
	if err != nil {
		return nil, err
	}
	actual := rodFishingStyle(rodID)
	var parts []skillBonus
	for _, name := range []string{"float", "spin", "bottom", "sea"} {
		st := t.Styles[name]
		if actual != "" && actual != name || actual == "" && !slices.Contains(st.RigTypes, rigKind) {
			continue
		}
		var progress float64
		err := tx.QueryRow("SELECT progress FROM skill_state WHERE userid=? AND category=?", user, st.Category).Scan(&progress)
		if errors.Is(err, sql.ErrNoRows) {
			progress, err = t.DefaultProgress, nil
		}
		if err != nil {
			return nil, err
		}
		points := map[int]int{}
		rows, err := tx.Query("SELECT skill,points FROM skill_points WHERE userid=? AND category=?", user, st.Category)
		if err != nil {
			return nil, err
		}
		for rows.Next() {
			var skill, n int
			if err = rows.Scan(&skill, &n); err != nil {
				rows.Close()
				return nil, err
			}
			if limit := st.Caps[fmt.Sprint(skill)]; limit > 0 {
				points[skill] = min(n, limit)
			}
		}
		rows.Close()
		level := func(ids ...int) int {
			best := 0
			for _, id := range ids {
				best = max(best, max(0, points[id]))
			}
			return best
		}
		rig := st.Rigs[fmt.Sprint(rigKind)]
		b := skillBonus{categories: []int{st.Category}}
		size, rare := t.progressSize(progress), t.progressRare(progress)
		tech := st.TechPer * float64(level(rig["rare"]...))
		b.catch = 1 + st.CatchPer*float64(level(rig["catch"]...))
		var control float64
		if name == "float" {
			// Hand, Bologna and match rods carry the cast and control skill;
			// a spinning reel adds its own cast levels.
			cast, ok := st.Rods[itemPrefix(rodID)]
			if !ok {
				cast = rig["cast"]
			}
			levels := level(cast...)
			control = st.ControlPer * float64(levels)
			if strings.HasPrefix(strings.ToLower(reelID), "spin") {
				levels += level(st.Reels["spin"]...)
			}
			b.cast = 1 + st.CastPer*float64(levels)
		} else {
			rodIDs := st.Rods[itemPrefix(rodID)]
			rodLevel, reelLevel := level(rodIDs...), level(st.Reels[itemPrefix(reelID)]...)
			controlLevel := rodLevel
			if st.Control != nil && !slices.ContainsFunc(rodIDs, func(id int) bool { return slices.Contains(st.Control, id) }) {
				controlLevel = 0
			}
			control = st.ControlPer * float64(controlLevel)
			rigCast := st.CastPer
			if st.RigCastPer != nil {
				rigCast = *st.RigCastPer
			}
			b.cast = 1 + st.CastPer*float64(rodLevel+reelLevel) + rigCast*float64(level(rig["cast"]...))
		}
		b.size, b.star, b.rareWeight = 1+size, rare+tech, 1+rare*t.RareGain
		b.strength = max(0.5, 1-control)
		parts = append(parts, b)
	}
	if len(parts) == 0 {
		return nil, nil
	}
	// merge_bonus: multipliers multiply, star chances add.
	out := parts[0]
	if len(parts) > 1 {
		stars := []float64{out.star}
		for _, p := range parts[1:] {
			out.size *= p.size
			out.catch *= p.catch
			out.rareWeight *= p.rareWeight
			out.strength *= p.strength
			out.cast *= p.cast
			stars = append(stars, p.star)
			out.categories = append(out.categories, p.categories...)
		}
		out.strength = max(0.5, out.strength)
		out.star = pySum(stars)
	}
	return &out, nil
}
