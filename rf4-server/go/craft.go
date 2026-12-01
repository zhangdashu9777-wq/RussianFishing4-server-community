package main

import (
	"bytes"
	"database/sql"
	"encoding/json"
	"errors"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

// Crafting (9/1, handlers._cook): fires, stoves, pots, stills and the
// workbench. The recipe's skill category sets the output and gains 5%.

type craftSlot struct {
	Slot  string   `json:"slot"`
	Qty   int64    `json:"qty"`
	Items []string `json:"items"`
}

type craftRecipe struct {
	Product   string      `json:"product"`
	Skill     int         `json:"skill"`
	Subskill  int         `json:"subskill"`
	S58       *string     `json:"s58"`
	Materials []craftSlot `json:"materials"`
	Tools     []craftSlot `json:"tools"`
}

// accepts is craft.slot_accepts: an empty list takes any item.
func (c craftSlot) accepts(item string) bool {
	return item != "" && (len(c.Items) == 0 || slices.Contains(c.Items, item))
}

// need is craft.required_quantity: a tool slot's 0 counts as 1.
func (c craftSlot) need() int64 { return max(1, c.Qty) }

var craftDefs struct {
	sync.Mutex
	dir     string
	recipes map[string]craftRecipe
}

// craftRecipes reads data/craft_defs.json once per data directory.
func (s *service) craftRecipes() (map[string]craftRecipe, error) {
	dir := filepath.Dir(s.catalog.dir)
	craftDefs.Lock()
	defer craftDefs.Unlock()
	if craftDefs.recipes == nil || craftDefs.dir != dir {
		var raw struct{ Recipes map[string]craftRecipe }
		if err := readJSON(dir, "craft_defs.json", &raw); err != nil {
			return nil, err
		}
		craftDefs.dir, craftDefs.recipes = dir, raw.Recipes
	}
	return craftDefs.recipes, nil
}

type craftPick struct {
	slot, item string
	guid       []byte
}

type craftRequest struct {
	recipe           string
	tools, materials []craftPick
	customName       string
}

// parseCraftRequest is craft.parse_request: DTO8 holds the recipe, the tool
// and material slot arrays, a flag, an optional name and a count.
func parseCraftRequest(b []byte) *craftRequest {
	if len(b) < 8 || !bytes.Equal(b[:3], []byte{1, 0, 1}) || le.Uint32(b[3:]) != 8 {
		return nil
	}
	pos := 7
	bad := false
	str := func() string {
		if pos >= len(b) {
			bad = true
			return ""
		}
		n := int(b[pos])
		pos++
		if n == 0xff {
			return ""
		}
		if pos+n > len(b) || !utf8.Valid(b[pos:pos+n]) {
			bad = true
			return ""
		}
		pos += n
		return string(b[pos-n : pos])
	}
	slotsOf := func() []craftPick {
		if bad || pos+6 > len(b) || !bytes.Equal(b[pos:pos+4], []byte{3, 2, '1', '1'}) {
			bad = true
			return nil
		}
		count := int(le.Uint16(b[pos+4:]))
		pos += 6
		var out []craftPick
		seen := map[string]bool{}
		for range count {
			if pos+5 > len(b) || b[pos] != 1 || le.Uint32(b[pos+1:]) != 9 {
				bad = true
				return nil
			}
			pos += 5
			slot := str()
			if bad || slot == "" || seen[slot] || pos+16 > len(b) {
				bad = true
				return nil
			}
			seen[slot] = true
			g := bytes.Clone(b[pos : pos+16])
			pos += 16
			if item := str(); !bad && item != "" {
				out = append(out, craftPick{slot, item, g})
			} else {
				bad = true
				return nil
			}
		}
		return out
	}
	r := &craftRequest{}
	if r.recipe = str(); bad || r.recipe == "" {
		return nil
	}
	r.tools = slotsOf()
	r.materials = slotsOf()
	if bad || pos >= len(b) || b[pos] > 1 {
		return nil
	}
	pos++
	if pos+2 <= len(b) && b[pos] == 0xff && b[pos+1] == 0xff {
		pos += 2
	} else {
		r.customName = str()
	}
	if bad || pos+4 > len(b) {
		return nil
	}
	pos += 4
	if tail := b[pos:]; len(tail) > 2 || slices.ContainsFunc(tail, func(v byte) bool { return v != 0 }) {
		return nil
	}
	return r
}

const (
	cookCategory     = 6
	feedCategory     = 7
	lureCategory     = 8
	maxCookPercent   = 1000.0
	feedOutput       = 60
	pvaNetOutput     = 10
	feedStack        = 60
	craftMaxBatch    = 15
	baitLiveMaxBatch = 50
	leaderClass      = 13
	feedClass        = 46
	pvaStickClass    = 30
	pvaNetClass      = 61
)

var managedCategories = []int{1, 2, 3, 11, baitCategory, cookCategory, feedCategory, lureCategory}

// craftOutput is craft.output_quantity.
func craftOutput(progress float64, skill int, points int64) int64 {
	bonus := max(0, int64(progress)-100)
	switch skill {
	case cookCategory:
		return 10 + 10*bonus
	case baitCategory:
		return 10*(1+max(0, points)) + bonus
	}
	return 1 + bonus
}

// feedParts is craft.feed_parts: what the player put into a mix.
type feedParts struct {
	Base  []string `json:"base"`
	Adds  [][]any  `json:"adds"`
	Aroma []string `json:"aroma"`
	Qty   int64    `json:"qty"`
	// Keepnet bait and taxidermy record other metadata in the same column.
	BaitfishLength *float64       `json:"baitfish_length_mm"`
	BaitfishWeight *float64       `json:"baitfish_weight_g"`
	SpecimenFish   map[string]any `json:"specimen_fish"`
	SpecimenName   string         `json:"specimen_name"`
}

// encode is json.dumps(parts, ensure_ascii=False) in the dict's own order.
func (p *feedParts) encode() string {
	list := func(v []string) string {
		out := make([]string, len(v))
		for k, s := range v {
			out[k] = pyJSON(s)
		}
		return "[" + strings.Join(out, ", ") + "]"
	}
	adds := make([]string, len(p.Adds))
	for k, a := range p.Adds {
		parts := make([]string, len(a))
		for n, v := range a {
			parts[n] = pyJSON(v)
		}
		adds[k] = "[" + strings.Join(parts, ", ") + "]"
	}
	return `{"base": ` + list(p.Base) + `, "adds": [` + strings.Join(adds, ", ") + `], "aroma": ` + list(p.Aroma) +
		`, "qty": ` + strconv.FormatInt(p.Qty, 10) + "}"
}

func feedPartKind(slot string) string {
	switch {
	case slot == "" || strings.Contains(slot, "pva_material") || slot == "craft_mat_feed_dry":
		return ""
	case strings.Contains(slot, "aroma"):
		return "aroma"
	case strings.Contains(slot, "add"):
		return "adds"
	case strings.Contains(slot, "mix") || strings.HasPrefix(slot, "craft_mat_"):
		return "base"
	}
	return ""
}

func makeFeedParts(materials []craftPick, rec craftRecipe) *feedParts {
	p := &feedParts{Base: []string{}, Adds: [][]any{}, Aroma: []string{}}
	for _, sl := range rec.Materials {
		if sl.Slot == "craft_mat_feed_dry" {
			p.Qty = sl.need()
			break
		}
	}
	for _, m := range materials {
		switch feedPartKind(m.slot) {
		case "adds":
			p.Adds = append(p.Adds, []any{m.item, nil})
		case "aroma":
			p.Aroma = append(p.Aroma, m.item)
		case "base":
			p.Base = append(p.Base, m.item)
		}
	}
	return p
}

// sameParts is inventory._parts_match: no record matches only no parts.
func sameParts(tx *sql.Tx, user int64, guid []byte, parts string) (bool, error) {
	var have string
	err := tx.QueryRow("SELECT parts FROM item_parts WHERE userid=? AND guid=?", user, guid).Scan(&have)
	if errors.Is(err, sql.ErrNoRows) {
		return parts == "", nil
	}
	if err != nil || parts == "" {
		return false, err
	}
	var x, y any
	if json.Unmarshal([]byte(have), &x) != nil || json.Unmarshal([]byte(parts), &y) != nil {
		return false, nil
	}
	return reflect.DeepEqual(x, y), nil
}

func writeParts(tx *sql.Tx, user int64, guid []byte, parts string) error {
	if parts == "" {
		return nil
	}
	_, err := tx.Exec("INSERT INTO item_parts(userid,guid,parts) VALUES(?,?,?) ON CONFLICT(userid,guid) DO UPDATE SET parts=excluded.parts", user, guid, parts)
	return err
}

type stackRow struct {
	id, count int64
	guid      []byte
}

// ownStacks lists the product's rows that are not tour rentals.
func ownStacks(tx *sql.Tx, user int64, stock rigStock, item string) ([]stackRow, error) {
	rows, err := tx.Query("SELECT id,guid,count FROM inventory WHERE userid=? AND item_id=? ORDER BY id", user, item)
	if err != nil {
		return nil, err
	}
	var list []stackRow
	for rows.Next() {
		var r stackRow
		if err = rows.Scan(&r.id, &r.guid, &r.count); err != nil {
			rows.Close()
			return nil, err
		}
		list = append(list, r)
	}
	rows.Close()
	var out []stackRow
	for _, r := range list {
		rent, err := stock.rental(string(r.guid))
		if err != nil && !errors.Is(err, errRevokedRental) {
			return nil, err
		}
		if err == nil && rent.grant == "" {
			out = append(out, r)
		}
	}
	return out, nil
}

func insertProduct(tx *sql.Tx, user int64, item string, qty int64, parts string, now int64) ([]byte, error) {
	g := randomBytes(16)
	if _, err := tx.Exec("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,0,?,?)", user, g, item, qty, now); err != nil {
		return nil, err
	}
	return g, writeParts(tx, user, g, parts)
}

// craftStack is inventory.add_purchase(stackable=True): the largest free
// stack whose recorded ingredients match takes the output.
func craftStack(tx *sql.Tx, user int64, stock rigStock, item string, qty int64, parts string, now int64) ([]byte, int64, error) {
	list, err := ownStacks(tx, user, stock, item)
	if err != nil {
		return nil, 0, err
	}
	mounted, err := mountedGUIDs(tx, user)
	if err != nil {
		return nil, 0, err
	}
	var keep *stackRow
	for k := range list {
		r := &list[k]
		if mounted[string(r.guid)] {
			continue
		}
		if ok, err := sameParts(tx, user, r.guid, parts); err != nil {
			return nil, 0, err
		} else if ok && (keep == nil || r.count > keep.count) {
			keep = r
		}
	}
	if keep == nil {
		g, err := insertProduct(tx, user, item, qty, parts, now)
		return g, qty, err
	}
	total := keep.count + qty
	if _, err = tx.Exec("UPDATE inventory SET count=?,price=0 WHERE id=?", total, keep.id); err != nil {
		return nil, 0, err
	}
	return keep.guid, total, writeParts(tx, user, keep.guid, parts)
}

type craftMade struct {
	guid       []byte
	qty, total int64
}

// craftStacked is inventory.add_stacked: groups of at most max, oversized
// old groups split first, open groups filled before new ones.
func craftStacked(tx *sql.Tx, user int64, stock rigStock, item string, qty, maxStack int64, parts string, now int64) ([]craftMade, error) {
	list, err := ownStacks(tx, user, stock, item)
	if err != nil {
		return nil, err
	}
	var out []craftMade
	for _, r := range list {
		if r.count <= maxStack {
			continue
		}
		if _, err = tx.Exec("UPDATE inventory SET count=? WHERE id=?", maxStack, r.id); err != nil {
			return nil, err
		}
		for left := r.count - maxStack; left > 0; {
			n := min(maxStack, left)
			g, err := insertProduct(tx, user, item, n, "", now)
			if err != nil {
				return nil, err
			}
			for _, t := range stock.meta {
				col := baitMetaColumns[t]
				if _, err = tx.Exec("INSERT OR REPLACE INTO "+t+"(userid,guid,"+col+") SELECT userid,?,"+col+" FROM "+t+" WHERE userid=? AND guid=?", g, user, r.guid); err != nil {
					return nil, err
				}
			}
			out = append(out, craftMade{g, 0, n})
			left -= n
		}
		out = append(out, craftMade{r.guid, 0, maxStack})
	}
	if list, err = ownStacks(tx, user, stock, item); err != nil {
		return nil, err
	}
	left := qty
	for _, r := range list {
		if left <= 0 {
			break
		}
		if ok, err := sameParts(tx, user, r.guid, parts); err != nil {
			return nil, err
		} else if !ok || r.count >= maxStack {
			continue
		}
		add := min(maxStack-r.count, left)
		if _, err = tx.Exec("UPDATE inventory SET count=? WHERE id=?", r.count+add, r.id); err != nil {
			return nil, err
		}
		if err = writeParts(tx, user, r.guid, parts); err != nil {
			return nil, err
		}
		out = append(out, craftMade{r.guid, add, r.count + add})
		left -= add
	}
	for left > 0 {
		n := min(maxStack, left)
		g, err := insertProduct(tx, user, item, n, parts, now)
		if err != nil {
			return nil, err
		}
		out = append(out, craftMade{g, n, n})
		left -= n
	}
	return out, nil
}

// activateHappyHourTx is progression.activate_happy_hour: a premium
// account starts today's Happy Hour; a second activation keeps its start.
func activateHappyHourTx(tx *sql.Tx, user int64, stamp int64) error {
	var premium int64
	err := tx.QueryRow("SELECT premium_until FROM xp_entitlements WHERE userid=?", user).Scan(&premium)
	if errors.Is(err, sql.ErrNoRows) || err == nil && premium <= stamp {
		return nil
	}
	if err != nil {
		return err
	}
	_, err = tx.Exec(`INSERT INTO xp_happy_hour(userid,utc_day,activated,activated_at) VALUES(?,?,1,?)
        ON CONFLICT(userid,utc_day) DO UPDATE SET activated=1,
        activated_at=CASE WHEN activated=0 THEN excluded.activated_at ELSE activated_at END`, user, stamp/86400, stamp)
	return err
}

type specimenPrice struct {
	currency string
	price    int64
}

// specimens.PRICES: taxidermy recipes and their price.
var specimenPrices = map[string]specimenPrice{
	"craft_fish_board_s": {"money", 80000}, "craft_fish_board_m": {"money", 160000}, "craft_fish_board_l": {"money", 320000},
	"craft_fish_stand_xl": {"gold", 100}, "craft_fish_ceil_xxl": {"gold", 200},
}

// craftFail is _craft_fail: the cooking category with success false.
func (s *service) craftFail(tx *sql.Tx, user int64) ([]byte, []serverPush, error) {
	category, err := s.skillCategory(tx, user, cookCategory)
	if err != nil {
		return nil, nil, err
	}
	return craftResult(false, nil, nil, category, nil, nil), nil, nil
}

func slotOf(list []craftSlot, slot string) *craftSlot {
	for k := range list {
		if list[k].Slot == slot {
			return &list[k]
		}
	}
	return nil
}

func ownedItem(tx *sql.Tx, user int64, guid []byte) (string, int64, bool, error) {
	var item string
	var count int64
	err := tx.QueryRow("SELECT item_id,count FROM inventory WHERE userid=? AND guid=?", user, guid).Scan(&item, &count)
	if errors.Is(err, sql.ErrNoRows) {
		return "", 0, false, nil
	}
	return item, count, err == nil, err
}

// craft handles 9/1 for recipes made from backpack materials. Recipes fed
// from the keepnet and taxidermy are not ported yet and fail.
func (s *service) craft(user int64, args []byte, now time.Time) ([]byte, []serverPush, error) {
	recipes, err := s.craftRecipes()
	if err != nil {
		return nil, nil, err
	}
	assets, err := loadCraftAssets()
	if err != nil {
		return nil, nil, err
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	req := parseCraftRequest(args)
	if req == nil {
		return s.craftFail(tx, user)
	}
	stock, err := loadRigStock(tx, user)
	if err != nil {
		return nil, nil, err
	}
	for _, m := range slices.Concat(req.materials, req.tools) {
		if r, err := stock.rental(string(m.guid)); errors.Is(err, errRevokedRental) || err == nil && r.grant != "" {
			return nil, nil, errors.New("旅行租借装备不能用作制作材料或工具。")
		} else if err != nil {
			return nil, nil, err
		}
	}
	rec, ok := recipes[req.recipe]
	product, known := assets.Products[rec.Product]
	if !ok || rec.Product == "" || !known {
		return s.craftFail(tx, user)
	}
	if rec.S58 != nil && specimenPrices[*rec.S58].currency != "" {
		return s.craftSpecimen(tx, user, req, rec, now.Unix())
	}
	if len(rec.Materials) > 0 && len(req.materials) == 0 || len(rec.Tools) > 0 && len(req.tools) == 0 {
		return s.craftFail(tx, user)
	}
	// Live bait, frogs and cut fish take their one material from the keepnet.
	fishRecipe := strings.HasPrefix(req.recipe, "craft_bait_livefish") || rec.Product == "baitfrog" ||
		len(rec.Materials) == 1 && (strings.Contains(strings.ToLower(rec.Materials[0].Slot), "fish") ||
			strings.Contains(strings.ToLower(rec.Materials[0].Slot), "squid"))
	var keepnetSource *craftPick
	need := map[string]int64{}
	var order []string
	for _, m := range req.materials {
		def := slotOf(rec.Materials, m.slot)
		item, count, found, err := ownedItem(tx, user, m.guid)
		if err != nil {
			return nil, nil, err
		}
		if fishRecipe && len(req.materials) == 1 && !found && def != nil && def.need() == 1 && def.accepts(m.item) {
			keepnetSource = &m
			continue
		}
		if def == nil || !found || item != m.item || !def.accepts(m.item) || count < def.need() {
			return s.craftFail(tx, user)
		}
		if _, ok := need[string(m.guid)]; !ok {
			order = append(order, string(m.guid))
		}
		need[string(m.guid)] += def.need()
	}
	for _, tool := range req.tools {
		def := slotOf(rec.Tools, tool.slot)
		item, _, found, err := ownedItem(tx, user, tool.guid)
		if err != nil {
			return nil, nil, err
		}
		if def == nil || !found || item != tool.item || !def.accepts(tool.item) {
			return s.craftFail(tx, user)
		}
	}
	category := 0
	if slices.Contains(managedCategories, rec.Skill) {
		category = rec.Skill
	}
	progress := 100.0
	var points int64
	if category != 0 {
		if err = tx.QueryRow("SELECT progress FROM skill_state WHERE userid=? AND category=?", user, category).Scan(&progress); errors.Is(err, sql.ErrNoRows) {
			progress, err = 0, nil
		}
		if err != nil {
			return nil, nil, err
		}
		if err = tx.QueryRow("SELECT points FROM skill_points WHERE userid=? AND category=? AND skill=?", user, category, rec.Subskill).Scan(&points); err != nil && !errors.Is(err, sql.ErrNoRows) {
			return nil, nil, err
		}
		for _, g := range s.catalog.skills.Categories {
			for _, sk := range g.Skills {
				if rec.Subskill != 0 && g.ID == category && sk.ID == rec.Subskill && progress < sk.Threshold {
					return s.craftFail(tx, user) // the sub-skill is still locked
				}
			}
		}
	}
	qty := craftOutput(progress, rec.Skill, points)
	var name string
	if err = tx.QueryRow("SELECT name FROM accounts WHERE userid=?", user).Scan(&name); err != nil {
		return nil, nil, err
	}
	// A crafted leader is as strong as its weakest material and may carry
	// the player's own signature.
	maker := name
	var leaderKg *float64
	var leaderMats string
	if product.Cls == leaderClass {
		if req.customName != "" {
			maker = req.customName
		}
		var mats []string
		seen := map[string]bool{}
		for _, m := range req.materials {
			item, count, found, err := ownedItem(tx, user, m.guid)
			if err != nil {
				return nil, nil, err
			}
			if !found {
				continue
			}
			if kg := assets.Kg[item]; kg > 0 && (leaderKg == nil || kg < *leaderKg) {
				leaderKg = &kg
			}
			if !seen[item] {
				seen[item] = true
				mats = append(mats, `{"item": `+pyJSON(item)+`, "count": `+strconv.FormatInt(max(count, 1), 10)+"}")
			}
		}
		if len(mats) > 0 {
			leaderMats = "[" + strings.Join(mats, ", ") + "]"
		}
	}
	var parts *feedParts
	switch {
	case rec.Skill == feedCategory:
		parts = makeFeedParts(req.materials, rec)
		switch product.Cls {
		case pvaNetClass:
			qty = pvaNetOutput
		case feedClass, pvaStickClass:
			qty = feedOutput
		default:
			qty = 1
		}
		if product.Cls == pvaStickClass {
			// A PVA stick holds the dry mix's own ingredients.
			for _, m := range req.materials {
				if m.slot != "craft_mat_feed_dry" {
					continue
				}
				inherited, err := readFeedParts(tx, user, string(m.guid))
				if err != nil {
					return nil, nil, err
				}
				if inherited != nil {
					parts.Base, parts.Adds, parts.Aroma = inherited.Base, inherited.Adds, inherited.Aroma
					if parts.Base == nil {
						parts.Base = []string{}
					}
					if parts.Adds == nil {
						parts.Adds = [][]any{}
					}
					if parts.Aroma == nil {
						parts.Aroma = []string{}
					}
				}
				break
			}
		}
	case req.recipe == "craft_crushed_boils":
		qty = 0
		for _, m := range rec.Materials {
			qty += m.need()
		}
	}
	partsJSON := ""
	if parts != nil {
		partsJSON = parts.encode()
	}
	// Take the materials: all of them or none.
	remaining := map[string]int64{}
	for _, g := range order {
		_, count, found, err := ownedItem(tx, user, []byte(g))
		if err != nil {
			return nil, nil, err
		}
		if !found || count < need[g] {
			return s.craftFail(tx, user)
		}
		remaining[g] = count - need[g]
	}
	for _, g := range order {
		if remaining[g] > 0 {
			_, err = tx.Exec("UPDATE inventory SET count=? WHERE userid=? AND guid=?", remaining[g], user, []byte(g))
		} else {
			_, err = tx.Exec("DELETE FROM inventory WHERE userid=? AND guid=?", user, []byte(g))
			for _, t := range stock.meta {
				if err == nil {
					_, err = tx.Exec("DELETE FROM "+t+" WHERE userid=? AND guid=?", user, []byte(g))
				}
			}
			if err == nil {
				_, err = tx.Exec("DELETE FROM lure_hooks WHERE userid=? AND lure_guid=?", user, []byte(g))
			}
		}
		if err != nil {
			return nil, nil, err
		}
	}
	stamp := now.Unix()
	var fromKeepnet *craftMade
	if keepnetSource != nil {
		made, ok, err := s.craftFromKeepnet(tx, user, stock, *keepnetSource, rec, qty, progress, points, stamp)
		if err != nil {
			return nil, nil, err
		}
		if !ok {
			return s.craftFail(tx, user)
		}
		fromKeepnet = &made
		order = append(order, string(keepnetSource.guid))
		remaining[string(keepnetSource.guid)] = 0
	}
	if err = activateHappyHourTx(tx, user, stamp); err != nil {
		return nil, nil, err
	}
	record := func(g []byte, who string) error {
		if leaderKg != nil {
			if _, err := tx.Exec("INSERT INTO item_strength(userid,guid,kg) VALUES(?,?,?) ON CONFLICT(userid,guid) DO UPDATE SET kg=excluded.kg", user, g, *leaderKg); err != nil {
				return err
			}
		}
		if who != "" {
			if _, err := tx.Exec("INSERT INTO item_maker(userid,guid,name) VALUES(?,?,?) ON CONFLICT(userid,guid) DO UPDATE SET name=excluded.name", user, g, who); err != nil {
				return err
			}
		}
		if leaderMats != "" {
			if _, err := tx.Exec("INSERT INTO item_leader_mat(userid,guid,mats) VALUES(?,?,?) ON CONFLICT(userid,guid) DO UPDATE SET mats=excluded.mats", user, g, leaderMats); err != nil {
				return err
			}
		}
		return nil
	}
	if s.catalog.backpack.Factory[rec.Product] == nil {
		return s.craftFail(tx, user) // no element template for the product yet
	}
	var made []craftMade
	switch {
	case fromKeepnet != nil:
		if err = record(fromKeepnet.guid, name); err != nil {
			return nil, nil, err
		}
		made = append(made, *fromKeepnet)
	case product.Stackable && (product.Cls == feedClass || product.Cls == pvaStickClass):
		if made, err = craftStacked(tx, user, stock, rec.Product, qty, feedStack, partsJSON, stamp); err != nil {
			return nil, nil, err
		}
		for _, m := range made {
			if err = record(m.guid, name); err != nil {
				return nil, nil, err
			}
		}
	case product.Stackable:
		g, total, err := craftStack(tx, user, stock, rec.Product, qty, partsJSON, stamp)
		if err == nil {
			err = record(g, maker)
		}
		if err != nil {
			return nil, nil, err
		}
		made = append(made, craftMade{g, qty, total})
	default:
		limit := int64(craftMaxBatch)
		switch {
		case strings.HasPrefix(req.recipe, "craft_bait_livefish"):
			limit = baitLiveMaxBatch
		case product.Cls == pvaNetClass:
			limit = pvaNetOutput
		}
		for range min(qty, limit) {
			g, err := insertProduct(tx, user, rec.Product, 1, partsJSON, stamp)
			if err == nil {
				err = record(g, maker)
			}
			if err != nil {
				return nil, nil, err
			}
			made = append(made, craftMade{g, 1, 1})
		}
	}
	multiplier, err := skillMultiplier(tx, user, now)
	if err != nil {
		return nil, nil, err
	}
	switch category {
	case cookCategory:
		_, err = addSkillProgress(tx, user, cookCategory, 5*multiplier, maxCookPercent)
	case lureCategory, feedCategory, baitCategory:
		_, err = addSkillProgress(tx, user, category, 5*multiplier, maxSkillPercent)
	}
	if err != nil {
		return nil, nil, err
	}
	// The statistics page's craft tab counts each completed craft.
	if _, err = recordItemCounter(tx, user, "craft", rec.Product); err != nil {
		return nil, nil, err
	}
	var panel, update [][]byte
	for _, m := range made {
		d := digDrop{rec.Product, m.guid, m.qty, m.total}
		if m.qty > 0 {
			el, err := s.dropElement(tx, user, d, m.qty)
			if err != nil {
				return nil, nil, err
			}
			panel = append(panel, el)
		}
		el, err := s.dropElement(tx, user, d, m.total)
		if err != nil {
			return nil, nil, err
		}
		update = append(update, el)
	}
	var categoryObj []byte
	if category != 0 {
		if categoryObj, err = s.skillCategory(tx, user, category); err != nil {
			return nil, nil, err
		}
	}
	// The recipe slots refresh in the same reply: a later craft must not
	// reuse a stale count or a spent GUID.
	products := map[string]bool{}
	for _, m := range made {
		products[string(m.guid)] = true
	}
	var refresh []string
	var spent [][]byte
	for _, g := range order {
		switch {
		case products[g]:
		case remaining[g] <= 0:
			spent = append(spent, []byte(g))
		default:
			refresh = append(refresh, g)
		}
	}
	var materials [][]byte
	if len(refresh) > 0 {
		if materials, err = s.parentedElements(tx, user, refresh); err != nil {
			return nil, nil, err
		}
	}
	reply := craftResult(true, panel, update, categoryObj, materials, spent)
	var pushes []serverPush
	if keepnetSource != nil {
		pushes = append(pushes, removalPush([][]byte{keepnetSource.guid}))
	}
	if len(update) > 0 {
		pushes = append(pushes, itemsPush(update))
	}
	return reply, pushes, tx.Commit()
}
