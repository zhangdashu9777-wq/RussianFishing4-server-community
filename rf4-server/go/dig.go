package main

import (
	"bytes"
	"database/sql"
	"errors"
	"time"
)

// Digging bait (skills.dig): a shovel or scoop gives each unlocked bait of
// its table, the basic one always and the others with a 30% chance. One dig
// adds 5% to the bait category (category 4).

type digSkill struct {
	id        int
	item      string
	threshold float64
}

var (
	shovelSkills = []digSkill{{101, "worm_01", 0}, {125, "muckworm", 0}, {114, "vypolzok_01", 75}, {116, "dorbeetle", 80},
		{118, "maybug_larva", 90}, {119, "gryllotalpa", 95}, {122, "unibeetle_larva", 100}}
	scoopSkills = []digSkill{{108, "bloodworm", 45}, {127, "watergrass", 45}, {111, "naiad", 55}, {109, "caddisfly", 70},
		{115, "black_leech", 80}, {121, "waterbug", 100}, {136, "gammarus_fresh", 100}}
	digTools = map[string][]digSkill{"tool_shovel": shovelSkills, "shovel_ny25": shovelSkills, "tool_scoop": scoopSkills}
)

const (
	baitCategory    = 4
	gainPerDig      = 5.0
	maxSkillPercent = 10000.0
)

// skillMultiplier is handlers._skill_multiplier: premium and Happy Hour
// each double skill progress.
func skillMultiplier(tx *sql.Tx, user int64, now time.Time) (float64, error) {
	m := 1.0
	var premium int64
	if err := tx.QueryRow("SELECT premium_until FROM xp_entitlements WHERE userid=?", user).Scan(&premium); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return 0, err
	}
	if premium > now.Unix() {
		m = 2
	}
	active, remaining, err := happyHourStatus(tx, user, now.Unix())
	if err != nil {
		return 0, err
	}
	if active && remaining > 0 {
		m *= 2
	}
	return m, nil
}

// addSkillProgress is skills.add_progress: capped at the category's limit.
func addSkillProgress(tx *sql.Tx, user int64, category int, gain, limit float64) (float64, error) {
	var current float64
	err := tx.QueryRow("SELECT progress FROM skill_state WHERE userid=? AND category=?", user, category).Scan(&current)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return 0, err
	}
	value := max(0, min(limit, current+gain))
	_, err = tx.Exec(`INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?)
        ON CONFLICT(userid,category) DO UPDATE SET progress=excluded.progress`, user, category, value)
	return value, err
}

type digDrop struct {
	item       string
	guid       []byte
	qty, total int64
}

// dig is skills.dig plus handlers._dig_tool: the drops enter the backpack.
func (s *service) dig(tx *sql.Tx, user int64, tool string, r pyRandom, now time.Time) ([]digDrop, error) {
	table := digTools[tool]
	multiplier, err := skillMultiplier(tx, user, now)
	if err != nil {
		return nil, err
	}
	progress, err := addSkillProgress(tx, user, baitCategory, gainPerDig*multiplier, maxSkillPercent)
	if err != nil {
		return nil, err
	}
	bonus := max(0, int64(progress)-100)
	points := map[int]int64{}
	rows, err := tx.Query("SELECT skill,points FROM skill_points WHERE userid=? AND category=?", user, baitCategory)
	if err != nil {
		return nil, err
	}
	for rows.Next() {
		var id int
		var n int64
		if err = rows.Scan(&id, &n); err != nil {
			rows.Close()
			return nil, err
		}
		points[id] = n
	}
	rows.Close()
	basic := 108
	if table[0].item == "worm_01" {
		basic = 101
	}
	var drops []digDrop
	for _, sk := range table {
		if progress < sk.threshold {
			continue
		}
		if sk.id != basic && r.uniform() > 0.30 {
			continue
		}
		t := s.catalog.backpack.Factory[sk.item]
		if t == nil {
			continue
		}
		qty := 10*(1+max(0, points[sk.id])) + bonus
		elements, err := s.deliverPurchase(tx, user, t, shopItem{Qty: int(qty), Stack: true}, 0, now.Unix())
		if err != nil || len(elements) != 1 {
			return nil, errors.Join(err, errors.New("挖饵入库失败。"))
		}
		guid := bytes.Clone(elements[0][t.GUID : t.GUID+16])
		var total int64
		if err = tx.QueryRow("SELECT count FROM inventory WHERE userid=? AND guid=?", user, guid).Scan(&total); err != nil {
			return nil, err
		}
		drops = append(drops, digDrop{sk.item, guid, qty, total})
	}
	return drops, nil
}

// dropElement is a drop's backpack element with the given count.
func (s *service) dropElement(tx *sql.Tx, user int64, d digDrop, count int64) ([]byte, error) {
	var created int64
	if err := tx.QueryRow("SELECT bought_at FROM inventory WHERE userid=? AND guid=?", user, d.guid).Scan(&created); err != nil {
		return nil, err
	}
	return s.inventoryElement(tx, user, packItem{s.catalog.backpack.Factory[d.item], string(d.guid), count, created, true, true}, nil, false)
}

// skillCategory is skills.build_category: the category's object (312) as
// the skill tree shows it now.
func (s *service) skillCategory(tx *sql.Tx, user int64, category int) ([]byte, error) {
	c := &s.catalog.skills
	st, err := readSkillSnapshot(tx, user, c.extra)
	if err != nil {
		return nil, err
	}
	tree := c.encode(st)
	var progress int
	for _, g := range c.Categories {
		if g.ID == category {
			progress = g.Progress
		}
	}
	marker := object(312)
	start := bytes.LastIndex(tree[:progress], marker)
	if progress == 0 || start < 0 {
		return nil, errors.New("skill category missing from the template")
	}
	end := bytes.Index(tree[progress:], marker)
	if end < 0 {
		end = len(tree) - 9 - progress // the last category ends with the array
	}
	return tree[start : progress+end], nil
}

// craftResult is handlers._result_response (DTO803), shared by 9/3 and 9/1.
func craftResult(success bool, panel, update [][]byte, category []byte, materials [][]byte, spent [][]byte) []byte {
	out := object(803)
	if success {
		out = append(out, 1)
	} else {
		out = append(out, 0)
	}
	array := func(list [][]byte) []byte {
		if len(list) == 0 {
			return []byte{0}
		}
		return array61(list)
	}
	out = append(out, array(panel)...)
	out = append(out, 0)
	if category == nil {
		category = []byte{0}
	}
	out = append(out, category...)
	out = append(out, 0, 0)
	out = append(out, array(update)...)
	out = append(out, array(materials)...)
	if len(spent) == 0 {
		return append(out, 0)
	}
	out = le.AppendUint16(append(out, 6), uint16(len(spent)))
	for _, g := range spent {
		out = append(out, g...)
	}
	return out
}

// digBait handles 9/3 (tool GUID) with an 803 and 22/4 (tool id) with an
// 800. A shovel or scoop also starts a premium account's Happy Hour.
func (s *service) digBait(user int64, sub byte, args []byte, r pyRandom, now time.Time) ([]byte, []serverPush, error) {
	params := typedArgs(args)
	tool := ""
	if sub == 3 {
		// The tool must be an owned backpack item.
		for _, v := range params {
			if g, ok := v.([]byte); ok {
				_ = s.accounts.db.QueryRow("SELECT item_id FROM inventory WHERE userid=? AND guid=?", user, g).Scan(&tool)
				break
			}
		}
	} else if len(params) > 0 {
		tool, _ = params[0].(string)
	}
	_, isTool := digTools[tool]
	if isTool {
		if err := s.activateHappyHour(user, now); err != nil {
			return nil, nil, err
		}
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	var drops []digDrop
	if isTool {
		if drops, err = s.dig(tx, user, tool, r, now); err != nil {
			return nil, nil, err
		}
	}
	var panel, update [][]byte
	for _, d := range drops {
		el, err := s.dropElement(tx, user, d, d.total)
		if err != nil {
			return nil, nil, err
		}
		update = append(update, el)
		if d.qty > 0 {
			if el, err = s.dropElement(tx, user, d, d.qty); err != nil {
				return nil, nil, err
			}
			panel = append(panel, el)
		}
	}
	var reply []byte
	if sub == 4 {
		reply = itemReply(update, nil, nil)
	} else {
		category, err := s.skillCategory(tx, user, baitCategory)
		if err != nil {
			return nil, nil, err
		}
		reply = craftResult(true, panel, update, category, nil, nil)
	}
	var pushes []serverPush
	if len(update) > 0 {
		pushes = append(pushes, itemsPush(update))
	}
	return reply, pushes, tx.Commit()
}
