package main

import (
	"database/sql"
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"sync"
	"time"
)

type drinkSpec struct {
	Percent float64 `json:"percent_per_serving"`
	Hours   float64 `json:"game_hours"`
	Alcohol *bool   `json:"alcohol"`
}

type drinkResultRules struct {
	Enabled       *bool  `json:"enabled"`
	RewardCards   *bool  `json:"reward_cards"`
	BonusItems    *bool  `json:"result_bonus_items"`
	ExpType       *int   `json:"exp_type"`
	RewardAlias   string `json:"reward_alias"`
	AlcoholType   *int   `json:"alcohol_type"`
	NonAlcohol    *int   `json:"nonalcohol_type"`
	AlcoholReward *int   `json:"alcohol_reward_type"`
	NonReward     *int   `json:"nonalcohol_reward_type"`
}

type drinkRules struct {
	Max    *int64               `json:"max_portions"`
	Items  map[string]drinkSpec `json:"items"`
	Result drinkResultRules     `json:"result_bonus"`
}

var drinkCache struct {
	mu    sync.Mutex
	stamp time.Time
	rules drinkRules
}

// loadDrinkRules is drinkxp.rules, reloaded when the file changes.
func loadDrinkRules(dir string) drinkRules {
	c := &drinkCache
	c.mu.Lock()
	defer c.mu.Unlock()
	path := filepath.Join(dir, "drink_xp_rules.json")
	info, err := os.Stat(path)
	if err != nil {
		return drinkRules{}
	}
	if !info.ModTime().Equal(c.stamp) {
		var r drinkRules
		if raw, err := os.ReadFile(path); err == nil && json.Unmarshal(raw, &r) == nil {
			c.rules, c.stamp = r, info.ModTime()
		}
	}
	return c.rules
}

func (r drinkRules) limit() int64 {
	if r.Max != nil {
		return *r.Max
	}
	return 50
}

func orInt(v *int, d int) int {
	if v != nil {
		return *v
	}
	return d
}

func orBool(v *bool, d bool) bool {
	if v != nil {
		return *v
	}
	return d
}

// grantDrink is drinkxp.grant: one more serving of this drink, capped, with
// its duration refreshed (game hours of 150 real seconds).
func (s *service) grantDrink(tx *sql.Tx, user int64, item string) error {
	r := loadDrinkRules(s.dataDir())
	spec, ok := r.Items[item]
	if !ok {
		return nil
	}
	_, err := tx.Exec(`INSERT INTO player_drink_xp VALUES(?,?,1,?) ON CONFLICT(userid,item_id) DO UPDATE SET
        portions=MIN(?,portions+1),remaining_seconds=excluded.remaining_seconds`, user, item, spec.Hours*3600/24, r.limit())
	return err
}

// elapseDrinks is drinkxp.elapse: active drinks run only while online.
func elapseDrinks(tx *sql.Tx, user, seconds int64) error {
	if _, err := tx.Exec("UPDATE player_drink_xp SET remaining_seconds=MAX(0,remaining_seconds-?) WHERE userid=?", max(0, seconds), user); err != nil {
		return err
	}
	_, err := tx.Exec("DELETE FROM player_drink_xp WHERE userid=? AND remaining_seconds<=0", user)
	return err
}

type drinkStatus struct {
	portions                     int64
	alcohol, nonalcohol, percent float64
	multiplier                   float64
	detail                       map[string]any
}

// drinkStatusOf is drinkxp.status: the active bonus, scaling every drink's
// servings down proportionally when their total exceeds the cap.
func (s *service) drinkStatusOf(tx *sql.Tx, user int64) (drinkStatus, error) {
	r := loadDrinkRules(s.dataDir())
	limit := r.limit()
	rows, err := tx.Query("SELECT item_id,portions,remaining_seconds FROM player_drink_xp WHERE userid=? AND remaining_seconds>0", user)
	if err != nil {
		return drinkStatus{}, err
	}
	type active struct {
		item     string
		portions int64
		percent  float64
		alcohol  bool
		left     float64
	}
	var list []active
	for rows.Next() {
		var a active
		if err := rows.Scan(&a.item, &a.portions, &a.left); err != nil {
			rows.Close()
			return drinkStatus{}, err
		}
		spec, ok := r.Items[a.item]
		if !ok {
			continue
		}
		a.portions = min(limit, a.portions)
		a.percent, a.alcohol = spec.Percent, orBool(spec.Alcohol, true)
		list = append(list, a)
	}
	rows.Close()
	total := int64(0)
	for _, a := range list {
		total += max(0, a.portions)
	}
	scale := 1.0
	if total > 0 {
		scale = min(1.0, float64(limit)/float64(total))
	}
	sorted := append([]active(nil), list...)
	sort.SliceStable(sorted, func(i, j int) bool { return sorted[i].percent > sorted[j].percent })
	alcohol, non, used := 0.0, 0.0, 0.0
	for _, a := range sorted {
		take := max(0.0, float64(a.portions)*scale)
		if take <= 0 {
			continue
		}
		used += take
		if a.alcohol {
			alcohol += a.percent * take
		} else {
			non += a.percent * take
		}
	}
	items := []any{}
	for _, a := range list {
		items = append(items, map[string]any{"item_id": a.item, "portions": a.portions, "percent_per_serving": pyFloat(a.percent),
			"alcohol": a.alcohol, "remaining_seconds": pyFloat(a.left)})
	}
	round6 := func(v float64) float64 { return pyRoundN(v, 6) }
	st := drinkStatus{portions: int64(math.RoundToEven(used)), alcohol: round6(alcohol), nonalcohol: round6(non),
		percent: round6(alcohol + non), multiplier: 1 + (alcohol+non)/100}
	st.detail = map[string]any{"portions": st.portions, "limit": limit, "alcohol_percent": pyFloat(st.alcohol),
		"nonalcohol_percent": pyFloat(st.nonalcohol), "percent": pyFloat(st.percent), "multiplier": pyFloat(st.multiplier), "items": items}
	return st, nil
}

// pyRoundN is Python round(x, n) for a float.
func pyRoundN(x float64, n int) float64 {
	v, _ := strconv.ParseFloat(strconv.FormatFloat(x, 'f', n, 64), 64)
	return v
}

// drinkRewardRows is drinkxp.reward_rows: the result panel's "reward"
// cards (811) for alcohol and non-alcohol bonuses, rounded up.
func drinkRewardRows(r drinkRules, base, alcohol, non float64) [][2]int64 {
	if !orBool(r.Result.Enabled, true) || !orBool(r.Result.RewardCards, true) {
		return nil
	}
	var rows [][2]int64
	for _, e := range []struct {
		kind    int
		percent float64
	}{{orInt(r.Result.AlcoholReward, 55), alcohol}, {orInt(r.Result.NonReward, 59), non}} {
		if e.percent > 0 {
			rows = append(rows, [2]int64{int64(e.kind), int64(math.Ceil(base * e.percent / 100.0))})
		}
	}
	return rows
}

// percentOf reads a stored percentage (0 when absent).
func percentOf(v any) float64 {
	if v == nil {
		return 0
	}
	return floatOf(v)
}
