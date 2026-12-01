package main

import (
	"bytes"
	"database/sql"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// Profile and record pages (playerrecords, trophytables, profileawards):
// 3/2 statistics, 3/16 awards, 3/17 trophy tables, 24/18 a player's
// profile, 24/19 their public identity and 24/24 a waterbody's named fish.

// wireSpecies is fishids.wire_species_id: history merges dots and
// underscores, the client keeps these eight dotted IDs.
var wireSpecies = map[string]string{"a_sleeper": "a.sleeper", "c_carp": "c.carp", "c_roach": "c.roach", "s_orfe": "s.orfe",
	"n_pike": "n.pike", "s_bream": "s.bream", "e_chub": "e.chub", "e_pikeperch": "e.pikeperch"}

func clampI32(v int64) uint32 { return uint32(min(max(v, 0), math.MaxInt32)) }

func putStr8(b []byte, s string) []byte {
	if len(s) > 254 {
		s = s[:254]
	}
	return append(append(b, byte(len(s))), s...)
}

func namedArray(name string, items [][]byte) []byte {
	out := le.AppendUint16(putStr8([]byte{3}, name), uint16(len(items)))
	for _, it := range items {
		out = append(out, it...)
	}
	return out
}

// catchRecord is one catch_history row as the profile shows it.
type catchRecord struct {
	species       string
	grade         sql.NullInt64
	weight        int64
	length        sql.NullFloat64
	xp            sql.NullInt64
	bait, place   sql.NullString
	caught        sql.NullFloat64
	total, trophy int64
	super         int64
}

const recordColumns = "species,grade,weight_g,length_m,xp,bait,place,caught_at"

func (r *catchRecord) scan(row interface{ Scan(...any) error }, extra ...any) error {
	return row.Scan(append([]any{&r.species, &r.grade, &r.weight, &r.length, &r.xp, &r.bait, &r.place, &r.caught}, extra...)...)
}

// baitClass is the bait's item class when it fits the client's enum.
func (s *service) baitClass(item string) byte {
	if c, ok := s.accounts.classes[item]; ok && c >= 0 && c < 128 {
		return byte(c)
	}
	return 0
}

// fishRecord is playerrecords._fish (DTO320); a missing record is null.
func (s *service) fishRecord(r *catchRecord) []byte {
	if r == nil {
		return []byte{0}
	}
	species := r.species
	if v, ok := wireSpecies[species]; ok {
		species = v
	}
	b := putStr8(object(320), species)
	b = append(b, byte(r.grade.Int64))
	b = le.AppendUint32(b, clampI32(r.weight))
	b = le.AppendUint32(b, math.Float32bits(float32(r.length.Float64)))
	b = le.AppendUint64(b, uint64(max(r.xp.Int64, 0)))
	b = append(b, s.baitClass(r.bait.String))
	b = str8(b, r.bait)
	b = str8(b, r.place)
	stamp := uint64(0)
	if r.caught.Valid {
		stamp = catchFiletime(r.caught.Float64)
	}
	b = le.AppendUint64(b, stamp)
	for _, v := range []int64{r.total, r.trophy, r.super, 0} {
		b = le.AppendUint32(b, clampI32(v))
	}
	return append(b, 0xff, 0)
}

const tieOrder = "caught_at IS NULL,caught_at ASC,guid ASC"
const gradeTotals = "COUNT(*),COALESCE(SUM(CASE WHEN grade=3 THEN 1 ELSE 0 END),0),COALESCE(SUM(CASE WHEN grade=4 THEN 1 ELSE 0 END),0)"

// bestCatch is playerrecords._best: the highest field, earliest on ties.
func bestCatch(tx *sql.Tx, user int64, field, method string) (*catchRecord, error) {
	q := "SELECT " + recordColumns + " FROM catch_history WHERE userid=? AND " + field + " IS NOT NULL"
	args := []any{user}
	if method != "" {
		q += " AND fishing_method=?"
		args = append(args, method)
	}
	var r catchRecord
	err := r.scan(tx.QueryRow(q+" ORDER BY "+field+" DESC,"+tieOrder+" LIMIT 1", args...))
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	return &r, err
}

// statisticsObject is playerrecords.statistics_object (DTO321).
func (s *service) statisticsObject(tx *sql.Tx, user int64) ([]byte, error) {
	var total, trophy, super, weight, species, escaped int64
	if err := tx.QueryRow("SELECT "+gradeTotals+",COALESCE(SUM(weight_g),0),COUNT(DISTINCT species) FROM catch_history WHERE userid=?", user).Scan(
		&total, &trophy, &super, &weight, &species); err != nil {
		return nil, err
	}
	if err := tx.QueryRow("SELECT escaped_fish FROM player_activity WHERE userid=?", user).Scan(&escaped); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	rows, err := tx.Query(`SELECT `+recordColumns+`,total,trophy,super FROM (
        SELECT *,ROW_NUMBER() OVER(PARTITION BY species ORDER BY weight_g DESC,`+tieOrder+`) AS position,
            COUNT(*) OVER(PARTITION BY species) AS total,
            SUM(CASE WHEN grade=3 THEN 1 ELSE 0 END) OVER(PARTITION BY species) AS trophy,
            SUM(CASE WHEN grade=4 THEN 1 ELSE 0 END) OVER(PARTITION BY species) AS super
        FROM catch_history WHERE userid=?) WHERE position=1 ORDER BY species`, user)
	if err != nil {
		return nil, err
	}
	var fish [][]byte
	for rows.Next() {
		var r catchRecord
		if err = r.scan(rows, &r.total, &r.trophy, &r.super); err != nil {
			rows.Close()
			return nil, err
		}
		fish = append(fish, s.fishRecord(&r))
	}
	rows.Close()
	b := object(321)
	for _, v := range []int64{total, trophy, super, escaped, species} {
		b = le.AppendUint32(b, clampI32(v))
	}
	b = le.AppendUint32(b, math.Float32bits(float32(float64(weight)/1000)))
	b = append(b, namedArray("129", fish)...)
	heaviest, err := bestCatch(tx, user, "weight_g", "")
	if err != nil {
		return nil, err
	}
	b = append(append(b, s.fishRecord(heaviest)...), 0, 0, 0)
	b = le.AppendUint64(b, 0)
	richest, err := bestCatch(tx, user, "xp", "")
	if err != nil {
		return nil, err
	}
	b = append(b, s.fishRecord(richest)...)
	xp := int64(0)
	if richest != nil {
		xp = max(richest.xp.Int64, 0)
	}
	b = le.AppendUint64(b, uint64(xp))
	for _, method := range []string{"float", "spin", "bottom"} {
		r, err := bestCatch(tx, user, "weight_g", method)
		if err != nil {
			return nil, err
		}
		b = append(b, s.fishRecord(r)...)
	}
	// Rod and rig pages count only catches that recorded their equipment.
	for _, g := range []struct{ column, name string }{{"rod_type", "125"}, {"rig_type", "126"}} {
		rows, err := tx.Query("SELECT "+g.column+","+gradeTotals+" FROM catch_history WHERE userid=? AND "+g.column+
			" IS NOT NULL GROUP BY "+g.column+" ORDER BY "+g.column, user)
		if err != nil {
			return nil, err
		}
		var list [][]byte
		for rows.Next() {
			var kind, n, t, sp int64
			if err = rows.Scan(&kind, &n, &t, &sp); err != nil {
				rows.Close()
				return nil, err
			}
			tid := uint32(316)
			if g.name == "126" {
				tid = 317
			}
			el := append(object(tid), byte(kind))
			for _, v := range []int64{n, t, sp} {
				el = le.AppendUint32(el, clampI32(v))
			}
			list = append(list, el)
		}
		rows.Close()
		b = append(b, namedArray(g.name, list)...)
	}
	counters := func(kind string, entry func(item string, n int64) []byte) ([]byte, error) {
		rows, err := tx.Query("SELECT item_id,count FROM item_counters WHERE userid=? AND kind=? ORDER BY count DESC,item_id ASC", user, kind)
		if err != nil {
			return nil, err
		}
		defer rows.Close()
		var list [][]byte
		for rows.Next() {
			var item string
			var n int64
			if err = rows.Scan(&item, &n); err != nil {
				return nil, err
			}
			if item != "" {
				list = append(list, entry(item, n))
			}
		}
		return namedArray(map[string]string{"eat": "127", "craft": "128"}[kind], list), rows.Err()
	}
	countRow := func(item string, n int64) []byte {
		return le.AppendUint32(append(putStr8(append(object(319), s.baitClass(item)), item), 0xff), clampI32(n))
	}
	food, err := counters("eat", func(item string, n int64) []byte { return le.AppendUint32(putStr8(object(318), item), clampI32(n)) })
	if err != nil {
		return nil, err
	}
	crafted, err := counters("craft", countRow)
	if err != nil {
		return nil, err
	}
	b = append(append(b, food...), crafted...)
	rows, err = tx.Query("SELECT bait,COUNT(*) FROM catch_history WHERE userid=? GROUP BY bait ORDER BY bait IS NULL,bait", user)
	if err != nil {
		return nil, err
	}
	var baits [][]byte
	for rows.Next() {
		var bait sql.NullString
		var n int64
		if err = rows.Scan(&bait, &n); err != nil {
			rows.Close()
			return nil, err
		}
		if bait.String != "" {
			baits = append(baits, countRow(bait.String, n))
		}
	}
	rows.Close()
	b = append(b, namedArray("128", baits)...)
	return le.AppendUint32(b, 0), nil
}

// trophyTables is trophytables.tables: each waterbody's trophy-grade
// cells, best grade first, in the native catalogue's order.
func (s *service) trophyTables(tx *sql.Tx, user int64) ([][]byte, error) {
	if err := loadAwardData(filepath.Dir(s.catalog.dir)); err != nil {
		return nil, err
	}
	rows, err := tx.Query(`SELECT place,`+recordColumns+`,total,trophy,super FROM (
        SELECT *,ROW_NUMBER() OVER(PARTITION BY place,species ORDER BY grade DESC,weight_g DESC,`+tieOrder+`) AS position,
            COUNT(*) OVER(PARTITION BY place,species) AS total,
            SUM(CASE WHEN grade=3 THEN 1 ELSE 0 END) OVER(PARTITION BY place,species) AS trophy,
            SUM(CASE WHEN grade=4 THEN 1 ELSE 0 END) OVER(PARTITION BY place,species) AS super
        FROM catch_history WHERE userid=? AND grade IN (3,4) AND place IS NOT NULL) WHERE position=1`, user)
	if err != nil {
		return nil, err
	}
	cells := map[[2]string]*catchRecord{}
	for rows.Next() {
		var place string
		var r catchRecord
		if err = rows.Scan(&place, &r.species, &r.grade, &r.weight, &r.length, &r.xp, &r.bait, &r.place, &r.caught, &r.total, &r.trophy, &r.super); err != nil {
			rows.Close()
			return nil, err
		}
		cells[[2]string{place, r.species}] = &r
	}
	rows.Close()
	var out [][]byte
	for _, t := range awardData.tables {
		var fish [][]byte
		for _, sid := range t.species {
			if r := cells[[2]string{t.place, strings.ReplaceAll(sid, ".", "_")}]; r != nil {
				fish = append(fish, s.fishRecord(r))
			}
		}
		if len(fish) > 0 {
			out = append(out, append(putStr8(object(323), t.place), namedArray("129", fish)...))
		}
	}
	return out, nil
}

// profileAwards is profileawards.awards after its repair: hidden awards
// only reach their owner.
func (s *service) profileAwards(tx *sql.Tx, user int64, owner bool) ([][]byte, error) {
	if err := s.syncProfileAwards(tx, user); err != nil {
		return nil, err
	}
	if err := cardTables.load(filepath.Dir(s.catalog.dir)); err != nil {
		return nil, err
	}
	rows, err := tx.Query(`SELECT a.guid,a.item_id,a.awarded_at,a.flags,a.position FROM profile_awards a
        WHERE a.userid=? AND (a.source<>'inventory' OR EXISTS(
            SELECT 1 FROM inventory i WHERE i.userid=a.userid AND i.guid=a.guid
            AND i.item_id=a.item_id AND i.count>0 AND NOT EXISTS(
                SELECT 1 FROM discarded d WHERE d.userid=i.userid AND d.guid=i.guid)))
        ORDER BY a.awarded_at DESC,a.award_key`, user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out [][]byte
	for rows.Next() {
		var guid []byte
		var item string
		var at sql.NullFloat64
		var flags, position int64
		if err = rows.Scan(&guid, &item, &at, &flags, &position); err != nil {
			return nil, err
		}
		if owner || flags&1 == 0 {
			out = append(out, awardElement(guid, item, at, flags, position))
		}
	}
	return out, rows.Err()
}

// qualificationBadges is qualifications.badge_objects (DTO5010).
func qualificationBadges(tx *sql.Tx, user int64) ([][]byte, error) {
	rows, err := tx.Query("SELECT qualification_id,stage,awarded_at FROM qualification_badges WHERE userid=? ORDER BY qualification_id,stage", user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out [][]byte
	for rows.Next() {
		var id, stage int64
		var at sql.NullFloat64
		if err = rows.Scan(&id, &stage, &at); err != nil {
			return nil, err
		}
		stamp := uint64(0)
		if at.Valid && at.Float64 != 0 {
			stamp = catchFiletime(at.Float64)
		}
		out = append(out, le.AppendUint64(le.AppendUint32(append(object(5010), byte(id)), uint32(stage)), stamp))
	}
	return out, rows.Err()
}

// noArguments accepts an empty native request (count 0, flags, tail).
func noArguments(args []byte) bool {
	args = bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'})
	return len(args) == 0 || bytes.Equal(args, []byte{0, 0, 0}) || bytes.Equal(args, []byte{0, 0, 1})
}

// requestedPlayer is playerrecords.requested_userid: one positive Int32.
func requestedPlayer(args []byte) (int64, error) {
	args = bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'})
	if len(args) != 8 || args[0] != 1 || args[1] != 0 || args[2] != 0x0d && args[2] != 0x10 || args[7] > 1 {
		return 0, errors.New("个人主页请求参数无效。")
	}
	id := int64(int32(le.Uint32(args[3:])))
	if id <= 0 {
		return 0, errors.New("个人主页账号无效。")
	}
	return id, nil
}

func blob(b []byte) []byte { return append(le.AppendUint32([]byte{8}, uint32(len(b))), b...) }

// recordsCall answers the profile and record pages.
func (s *service) recordsCall(user int64, main, sub byte, args []byte, now time.Time) ([]byte, error) {
	target := user
	switch {
	case main == 3 && (sub == 16 || sub == 17) && !noArguments(args):
		return nil, map[byte]error{16: errors.New("奖赏请求参数无效。"), 17: errors.New("稀有鱼请求参数无效。")}[sub]
	case main == 24 && (sub == 18 || sub == 19):
		id, err := requestedPlayer(args)
		if err != nil {
			return nil, err
		}
		target = id
	case main == 24 && sub == 24:
		return s.namedFishListing(user, args, now)
	}
	if main != 3 || sub != 16 && sub != 17 {
		s.sessionTouch(target)
	}
	// Read the online clock before the transaction: it takes the database.
	s.clock.mu.Lock()
	online := s.clock.users[target] != nil
	s.clock.mu.Unlock()
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	var name string
	var level int64
	err = tx.QueryRow("SELECT name,level FROM accounts WHERE userid=?", target).Scan(&name, &level)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, errors.New("未找到此玩家。")
	}
	if err != nil {
		return nil, err
	}
	var out []byte
	switch {
	case main == 3 && sub == 2:
		out, err = s.statisticsObject(tx, target)
	case main == 3 && sub == 16:
		var awards [][]byte
		if awards, err = s.profileAwards(tx, target, true); err == nil {
			out = namedArray("185", awards)
		}
	case main == 3 && sub == 17:
		var tables [][]byte
		if tables, err = s.trophyTables(tx, target); err == nil {
			out = namedArray("132", tables)
		}
	case sub == 18:
		out, err = s.profileObject(tx, target, user == target)
		out = blob(out)
	case sub == 19:
		var trophies int64
		if err = tx.QueryRow("SELECT count(*) FROM catch_history WHERE userid=? AND grade IN (3,4)", target).Scan(&trophies); err != nil {
			return nil, err
		}
		b := putStr8(le.AppendUint32(object(2002), uint32(target)), name)
		b = le.AppendUint32(append(b, 0xff, 0xff, 0), clampI32(level))
		b = le.AppendUint32(b, clampI32(trophies))
		flag := byte(0)
		if online {
			flag = 1
		}
		out = blob(le.AppendUint32(append(b, flag, 0), 0))
	}
	if err != nil {
		return nil, err
	}
	return out, tx.Commit()
}

// profileObject is playerrecords.profile_reply's DTO2003.
func (s *service) profileObject(tx *sql.Tx, user int64, owner bool) ([]byte, error) {
	activity, _, err := activityObject(tx, user, 0)
	if err != nil {
		return nil, err
	}
	stats, err := s.statisticsObject(tx, user)
	if err != nil {
		return nil, err
	}
	awards, err := s.profileAwards(tx, user, owner)
	if err != nil {
		return nil, err
	}
	tables, err := s.trophyTables(tx, user)
	if err != nil {
		return nil, err
	}
	badges, err := qualificationBadges(tx, user)
	if err != nil {
		return nil, err
	}
	if err = cardTables.load(filepath.Dir(s.catalog.dir)); err != nil {
		return nil, err
	}
	rows, err := cardDeckRows(tx, user)
	if err != nil {
		return nil, err
	}
	var decks [][]byte
	for _, d := range rows {
		el, err := s.deckElement(tx, user, d)
		if err != nil {
			return nil, err
		}
		decks = append(decks, el)
	}
	b := append(le.AppendUint32(object(2003), uint32(user)), activity...)
	b = append(b, stats...)
	b = append(b, namedArray("186", nil)...)
	b = append(b, namedArray("311", nil)...)
	b = append(b, namedArray("185", awards)...)
	b = append(b, namedArray("132", tables)...)
	b = append(b, namedArray("207", badges)...)
	b = append(b, 0xff)
	return append(b, namedArray("364", decks)...), nil
}

// namedFishRules are the listing's settings in data/namedfish_rules.json.
type namedFishRules struct {
	History      bool    `json:"listing_history"`
	Preset       string  `json:"listing_preset"`
	ByUser       bool    `json:"listing_history_userid"`
	GrowthPerDay float64 `json:"growth_per_day"`
	MaxGrowth    float64 `json:"max_growth_multiplier"`
	Generation   float64 `json:"generation_bonus"`
}

// namedFishSize is namedfish.current_size: residents grow by day and by
// each recapture; length follows the cube root of the weight.
func (r namedFishRules) size(weight int64, length float64, created, caught, now int64) (int64, float64) {
	mult := 1 + r.GrowthPerDay*max(0, float64(now-created)/86400) + r.Generation*float64(max(0, caught))
	mult = min(r.MaxGrowth, max(1, mult))
	return max(1, int64(math.RoundToEven(float64(weight)*mult))), length * math.Pow(mult, 1.0/3.0)
}

func pyRound6(x float64) float64 {
	v, _ := strconv.ParseFloat(strconv.FormatFloat(x, 'f', 6, 64), 64)
	return v
}

// namedFishListing is 24/24: a waterbody's active named fish as the JSON
// blob of namedfish.listing_payload, each with at least one history entry.
func (s *service) namedFishListing(user int64, args []byte, now time.Time) ([]byte, error) {
	place := ""
	for _, v := range typedArgs(bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'})) {
		if p, ok := v.(string); ok && p != "" {
			place = p
			break
		}
	}
	if place == "" {
		_ = s.accounts.db.QueryRow("SELECT place FROM last_place WHERE userid=?", user).Scan(&place)
	}
	rules := namedFishRules{History: true, Preset: "full", GrowthPerDay: 0.004, MaxGrowth: 1.6, Generation: 0.01}
	if raw, err := os.ReadFile(filepath.Join(filepath.Dir(s.catalog.dir), "namedfish_rules.json")); err == nil {
		_ = json.Unmarshal(bytes.TrimPrefix(raw, []byte("\xef\xbb\xbf")), &rules)
	}
	fields := map[string][]string{"full": {"id", "catched", "weight", "length", "baitID"}, "no_catched": {"id", "weight", "length", "baitID"},
		"only_id": {"id"}, "only_catched": {"catched"}, "only_weight": {"weight"}, "only_length": {"length"}, "only_bait": {"baitID"}, "blank": {}}
	keys, ok := fields[strings.ToLower(rules.Preset)]
	if !ok {
		keys = fields["full"]
	}
	stamp := now.Unix()
	rows, err := s.accounts.db.Query(`SELECT id,system_id,name,owner_userid,coalesce(bait_id,''),created_at,base_weight_g,base_length_m,
        caught_count,history FROM named_fish WHERE place=? AND active=1 ORDER BY created_at DESC`, place)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var named []string
	for rows.Next() {
		var id, species, name, bait, history string
		var owner, created, weight, caught int64
		var length float64
		if err = rows.Scan(&id, &species, &name, &owner, &bait, &created, &weight, &length, &caught, &history); err != nil {
			return nil, err
		}
		// Ticks exceed float64's integers: keep the stored numbers exact.
		var entries []map[string]any
		var parsed []any
		d := json.NewDecoder(strings.NewReader(history))
		d.UseNumber()
		_ = d.Decode(&parsed)
		for _, e := range parsed {
			if m, ok := e.(map[string]any); ok {
				entries = append(entries, m)
			}
		}
		list := "[]"
		if rules.History {
			if len(entries) == 0 {
				w, l := rules.size(weight, length, created, caught, stamp)
				at := created
				if created == 0 {
					at = stamp
				}
				entries = []map[string]any{{"id": json.Number("0"), "catched": json.Number(strconv.FormatInt(at*10_000_000+621355968000000000, 10)),
					"weight": json.Number(strconv.FormatFloat(pyRound6(float64(w)/1000), 'g', -1, 64)), "length": json.Number(strconv.FormatFloat(pyRound6(l), 'g', -1, 64)), "baitID": bait}}
			}
			num := func(m map[string]any, k string) float64 {
				n, _ := m[k].(json.Number)
				v, _ := n.Float64()
				return v
			}
			integer := func(m map[string]any, k string) int64 {
				n, _ := m[k].(json.Number)
				if v, err := n.Int64(); err == nil {
					return v
				}
				v, _ := n.Float64()
				return int64(v)
			}
			var out []string
			for k, e := range entries {
				gram := int64(math.RoundToEven(num(e, "weight") * 1000))
				l := num(e, "length")
				if l == 0 {
					l = length
				}
				if gram == 0 {
					gram = weight
				}
				b, _ := e["baitID"].(string)
				if b == "" {
					b = bait
				}
				catcher := integer(e, "userid")
				if catcher == 0 {
					catcher = owner
				}
				entryID := integer(e, "id")
				if entryID == 0 {
					entryID = int64(k + 1)
				}
				if rules.ByUser {
					entryID = catcher
				}
				catched := integer(e, "catched")
				if catched != 0 {
					catched = max(0, catched/10_000_000-62135596800)
				}
				full := map[string]string{"id": strconv.FormatInt(entryID, 10),
					"catched": strconv.FormatInt(catched, 10),
					"weight":  pyJSON(pyFloat(pyRound6(float64(gram) / 1000))), "length": pyJSON(pyFloat(pyRound6(l))), "baitID": pyJSON(b)}
				var parts []string
				for _, key := range keys {
					parts = append(parts, `"`+key+`":`+full[key])
				}
				out = append(out, "{"+strings.Join(parts, ",")+"}")
			}
			list = "[" + strings.Join(out, ",") + "]"
		}
		named = append(named, `{"id":`+pyJSON(id)+`,"name":`+pyJSON(name)+`,"systemID":`+pyJSON(species)+`,"systemId":`+pyJSON(species)+
			`,"history":`+list+`,"cahhdnicmbn":`+pyJSON(id)+`,"kdihicjpggi":`+pyJSON(name)+`,"cemjmlpafmc":`+pyJSON(species)+`,"jfhjlnelijm":`+list+"}")
	}
	if err = rows.Err(); err != nil {
		return nil, err
	}
	body := `{"success":true,"modified":` + strconv.FormatInt(stamp, 10) + `,"placeid":` + pyJSON(place) + `,"placeID":` + pyJSON(place) +
		`,"namedfish":[` + strings.Join(named, ",") + "]}"
	return blob([]byte(body)), nil
}
