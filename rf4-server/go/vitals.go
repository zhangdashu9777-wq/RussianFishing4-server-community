package main

import (
	"bytes"
	"crypto/rand"
	"database/sql"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

const vitalsSchema = `CREATE TABLE IF NOT EXISTS player_vitals(userid INTEGER PRIMARY KEY,energy REAL NOT NULL,hunger REAL NOT NULL,
    comfort REAL NOT NULL,luck_penalty REAL NOT NULL,gcljiimpfdm REAL NOT NULL,cogbdbniaop REAL NOT NULL,temperature REAL NOT NULL,
    last_activity_at REAL NOT NULL,last_report TEXT,condition_at REAL,last_report_at REAL);
    CREATE TABLE IF NOT EXISTS vitals_requests(userid INTEGER NOT NULL,request_id TEXT NOT NULL,operation TEXT NOT NULL,
    signature TEXT NOT NULL,result TEXT NOT NULL,created_at REAL NOT NULL,activity_scope TEXT,PRIMARY KEY(userid,request_id));
    CREATE TABLE IF NOT EXISTS vitals_activity_scopes(userid INTEGER NOT NULL,scope TEXT NOT NULL,last_call_id INTEGER NOT NULL,PRIMARY KEY(userid,scope));
    CREATE TABLE IF NOT EXISTS kitchen_meals(userid INTEGER PRIMARY KEY,kitchen_id TEXT NOT NULL,game_day INTEGER NOT NULL,at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS item_counters(userid INTEGER NOT NULL,kind TEXT NOT NULL,item_id TEXT NOT NULL,count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(userid,kind,item_id));
    CREATE TABLE IF NOT EXISTS item_counter_events(userid INTEGER NOT NULL,kind TEXT NOT NULL,event_id TEXT NOT NULL,at INTEGER NOT NULL,
    PRIMARY KEY(userid,kind,event_id));
    CREATE TABLE IF NOT EXISTS player_drink_xp(userid INTEGER NOT NULL,item_id TEXT NOT NULL,portions INTEGER NOT NULL,
    remaining_seconds REAL NOT NULL,PRIMARY KEY(userid,item_id));`

// vitals is the player condition saved by rf4state.vitals.
type vitals struct {
	energy, hunger, comfort, luck, gclj, cogb, temperature float64
}

var defaultVitals = vitals{energy: 1, hunger: 1, comfort: 1, temperature: 15}

// Field kitchens (3/13) and the maps that have them.
var hotMealKitchens = map[string]bool{"kitchen_01": true, "kitchen_02": true, "kitchen_19": true}
var hotMealPlaces = map[string]bool{"level_001_lake": true, "level_002_kirzah_river": true, "level_019_american_pond": true}

const (
	idleEffortPerSecond    = 8000.0 * 24.0 / 3600.0
	runningEffortAboveIdle = 79.0 * idleEffortPerSecond
)

type vitalsRules struct {
	MaxOnlineGap             float64 `json:"max_online_gap"`
	HungerLoss               float64 `json:"hunger_loss_per_second"`
	HungerNeedsEnergy        *bool   `json:"hunger_loss_requires_energy"`
	EnergyRestore            float64 `json:"energy_restore_per_second"`
	EnergyRestoreHungerFloor float64 `json:"energy_restore_hunger_floor"`
	ActivityCostMax          float64 `json:"activity_cost_max_per_second"`
	ReelCost                 float64 `json:"reel_cost_per_second"`
	ComfortLoss              float64 `json:"comfort_loss_per_second"`
	ColdBelow                float64 `json:"comfort_cold_below"`
	HotAbove                 float64 `json:"comfort_hot_above"`
	ColdPerDegree            float64 `json:"comfort_cold_per_degree"`
	HeatPerDegree            float64 `json:"comfort_heat_per_degree"`
	TemperatureFollow        float64 `json:"temperature_follow_per_second"`
}

var builtinVitalsRules = vitalsRules{30, 1.0 / 3600.0, nil, 0.004 / 3.0, 0.1, 0.008 / 3.0, 0.0025 / 3.0, 1.0 / 10800.0, 20, 100, 0.000015, 0.000015, 0.05}

var vitalsRuleCache struct {
	mu    sync.Mutex
	stamp time.Time
	rules vitalsRules
}

// loadVitalsRules is vitals.rules: data/vitals_rules.json over the
// built-in defaults, reloaded when the file changes.
func loadVitalsRules(dir string) vitalsRules {
	c := &vitalsRuleCache
	c.mu.Lock()
	defer c.mu.Unlock()
	path := filepath.Join(dir, "vitals_rules.json")
	info, err := os.Stat(path)
	if err != nil {
		return builtinVitalsRules
	}
	if info.ModTime().Equal(c.stamp) {
		return c.rules
	}
	r := builtinVitalsRules
	if raw, err := os.ReadFile(path); err == nil {
		_ = json.Unmarshal(raw, &r)
	}
	c.stamp, c.rules = info.ModTime(), r
	return r
}

func clamp01(v float64) float64 { return max(0, min(1, v)) }

type vitalsRow struct {
	state               vitals
	condition, reportAt *float64
	report              sql.NullString
}

func readVitals(tx *sql.Tx, user int64) (vitalsRow, error) {
	r := vitalsRow{state: defaultVitals}
	var condition, reportAt sql.NullFloat64
	s := &r.state
	err := tx.QueryRow(`SELECT energy,hunger,comfort,luck_penalty,gcljiimpfdm,cogbdbniaop,temperature,condition_at,last_report,last_report_at
        FROM player_vitals WHERE userid=?`, user).Scan(&s.energy, &s.hunger, &s.comfort, &s.luck, &s.gclj, &s.cogb, &s.temperature,
		&condition, &r.report, &reportAt)
	if errors.Is(err, sql.ErrNoRows) {
		return vitalsRow{state: defaultVitals}, nil
	}
	if condition.Valid {
		r.condition = &condition.Float64
	}
	if reportAt.Valid {
		r.reportAt = &reportAt.Float64
	}
	return r, err
}

func saveVitals(tx *sql.Tx, user int64, s vitals, at float64, report sql.NullString, reportAt *float64) error {
	_, err := tx.Exec(`INSERT INTO player_vitals(userid,energy,hunger,comfort,luck_penalty,gcljiimpfdm,cogbdbniaop,temperature,
        last_activity_at,last_report,condition_at,last_report_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(userid) DO UPDATE SET energy=excluded.energy,hunger=excluded.hunger,comfort=excluded.comfort,
        luck_penalty=excluded.luck_penalty,gcljiimpfdm=excluded.gcljiimpfdm,cogbdbniaop=excluded.cogbdbniaop,
        temperature=excluded.temperature,last_activity_at=excluded.last_activity_at,last_report=excluded.last_report,
        condition_at=excluded.condition_at,last_report_at=excluded.last_report_at`,
		user, s.energy, s.hunger, s.comfort, s.luck, s.gclj, s.cogb, s.temperature, at, report, at, reportAt)
	return err
}

// elapsedOnline counts server-observed time only; longer gaps are offline.
func elapsedOnline(r vitalsRules, previous *float64, now float64) float64 {
	if previous == nil {
		return 0
	}
	e := now - *previous
	if e < 0 || e > r.MaxOnlineGap {
		return 0
	}
	return e
}

// advance is vitals._advance: hunger, energy, comfort and the temperature
// easing toward the map's air.
func advance(r vitalsRules, s *vitals, previous *float64, now float64, air *float64) float64 {
	elapsed := elapsedOnline(r, previous, now)
	if air != nil {
		if previous == nil {
			s.temperature = *air
		} else if elapsed > 0 {
			s.temperature += (*air - s.temperature) * min(1.0, elapsed*r.TemperatureFollow)
		}
	}
	if (r.HungerNeedsEnergy != nil && !*r.HungerNeedsEnergy) || s.energy < 1.0 {
		s.hunger = clamp01(s.hunger - elapsed*r.HungerLoss)
	}
	s.energy += elapsed * r.EnergyRestore * max(r.EnergyRestoreHungerFloor, s.hunger)
	loss := 0.0
	switch {
	case s.temperature < r.ColdBelow:
		loss = r.ComfortLoss + (r.ColdBelow-s.temperature)*r.ColdPerDegree
	case s.temperature > r.HotAbove:
		loss = r.ComfortLoss + (s.temperature-r.HotAbove)*r.HeatPerDegree
	}
	s.comfort = clamp01(s.comfort - elapsed*loss)
	return elapsed
}

func anchorAt(previous *float64, now float64) float64 {
	if previous == nil {
		return now
	}
	return max(now, *previous)
}

func ptr(v float64) *float64 { return &v }

func (s *service) dataDir() string { return filepath.Dir(s.catalog.dir) }

// refreshVitals is vitals.refresh_environment: advance online time and
// adopt the current map's air temperature (login, map entry, profile).
func (s *service) refreshVitals(tx *sql.Tx, user int64, air float64, now time.Time) (vitals, error) {
	r := loadVitalsRules(s.dataDir())
	row, err := readVitals(tx, user)
	if err != nil {
		return vitals{}, err
	}
	t := unixSeconds(now)
	advance(r, &row.state, row.condition, t, &air)
	report := ptr(t)
	if row.reportAt != nil {
		report = ptr(max(t, *row.reportAt))
	}
	return row.state, saveVitals(tx, user, row.state, anchorAt(row.condition, t), row.report, report)
}

// vitalsElement is DTO308: seven condition floats, FILETIME and the game
// clock minute offset (always 0 on this server).
func vitalsElement(s vitals, now time.Time) []byte {
	b := object(308)
	for _, v := range []float64{clamp01(s.energy), clamp01(s.hunger), clamp01(s.gclj), clamp01(s.comfort), clamp01(s.luck), s.temperature, clamp01(s.cogb)} {
		b = le.AppendUint32(b, math.Float32bits(float32(v)))
	}
	b = le.AppendUint64(b, uint64(int64((unixSeconds(now)+11644473600)*10_000_000)))
	return le.AppendUint32(b, 0)
}

// vitalsPush is the 2/2 HUD condition update.
func vitalsPush(s vitals, now time.Time) serverPush {
	payload := append([]byte{3, 3, '5', '2', '4', 1, 0}, vitalsElement(s, now)...)
	return serverPush{2, 2, append(payload, 1)}
}

func (s *service) vitalsSnapshot(user int64) (vitals, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return vitals{}, err
	}
	defer tx.Rollback()
	row, err := readVitals(tx, user)
	return row.state, err
}

// activityReport handles 3/9 (DTO309 every 12.5 s): bounded effort costs
// energy over the server-observed interval. It is acknowledged silently.
func (s *service) activityReport(user int64, args []byte, now time.Time) ([]serverPush, error) {
	if len(args) != 49 || args[0] != 2 || args[1] != 0 || !bytes.Equal(args[2:7], object(309)) || args[43] != 0x10 && args[43] != 0x0d || args[48] > 1 {
		return nil, nil
	}
	f := func(off int) float64 { return float64(math.Float32frombits(le.Uint32(args[off:]))) }
	elapsedReport, clientTime, effort := f(7+12), f(7+20), f(7+24)
	for _, v := range []float64{f(7), f(11), f(15), elapsedReport, f(7 + 16), clientTime, effort} {
		if math.IsNaN(v) || math.IsInf(v, 0) {
			return nil, nil
		}
	}
	if min(elapsedReport, f(7+16), clientTime, effort) < 0 {
		return nil, nil
	}
	tick := le.Uint32(args[44:])
	// Read the map before the transaction: the database has one connection.
	air := s.catalog.scene.temperature(s.currentPlace(user), now)
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	r := loadVitalsRules(s.dataDir())
	row, err := readVitals(tx, user)
	if err != nil {
		return nil, err
	}
	marker := sql.NullString{String: pyJSON([]any{pyFloat(clientTime), int64(tick)}), Valid: true}
	t := unixSeconds(now)
	if row.report.Valid && row.report.String == marker.String {
		return []serverPush{vitalsPush(row.state, now)}, tx.Commit()
	}
	advance(r, &row.state, row.condition, t, &air)
	elapsed := elapsedOnline(r, row.reportAt, t)
	intensity := 0.0
	if elapsedReport > 0 {
		intensity = clamp01((effort/elapsedReport - idleEffortPerSecond) / runningEffortAboveIdle)
	}
	row.state.energy = clamp01(row.state.energy - elapsed*r.ActivityCostMax*intensity)
	report := ptr(t)
	if row.reportAt != nil {
		report = ptr(max(t, *row.reportAt))
	}
	if err = saveVitals(tx, user, row.state, anchorAt(row.condition, t), marker, report); err != nil {
		return nil, err
	}
	return []serverPush{vitalsPush(row.state, now)}, tx.Commit()
}

// spendReeling is vitals.spend_reeling: 14/7 reeling costs extra energy.
func (s *service) spendReeling(user int64, seconds, ratio float64, now time.Time) error {
	r := loadVitalsRules(s.dataDir())
	cost := min(seconds, 5.0) * r.ReelCost * min(ratio, 3.0)
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	row, err := readVitals(tx, user)
	if err != nil {
		return err
	}
	if cost > 0 {
		row.state.energy = clamp01(row.state.energy - cost)
	}
	if err = saveVitals(tx, user, row.state, anchorAt(row.condition, unixSeconds(now)), row.report, row.reportAt); err != nil {
		return err
	}
	return tx.Commit()
}

// gameDay is weather.day_number: one world day per real hour.
func gameDay(now time.Time) int64 {
	return 98767 + int64(math.Floor((unixSeconds(now)-1793948400.0)/3600))
}

// hotMeal handles 3/13: a field kitchen refills energy, hunger and comfort
// once per game day; a repeat is silently accepted without effect.
func (s *service) hotMeal(user int64, args []byte, now time.Time) ([]byte, []serverPush, error) {
	if len(args) < 5 || args[0] != 1 || args[1] != 0 || args[2] != 0x14 || int(args[3])+4 > len(args) {
		return nil, nil, errors.New("热饭请求参数无效。")
	}
	kitchen := string(args[4 : 4+int(args[3])])
	if !hotMealKitchens[kitchen] {
		return nil, nil, errors.New("这里没有可以使用的野外厨房。")
	}
	place := s.currentPlace(user)
	if !hotMealPlaces[place] {
		return nil, nil, errors.New("只有克马羚诺也湖、埃尔克湖和惟有诺克河有野外厨房。")
	}
	day := gameDay(now)
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	var last int64
	err = tx.QueryRow("SELECT game_day FROM kitchen_meals WHERE userid=?", user).Scan(&last)
	if err == nil && last >= day {
		return []byte{0}, nil, nil
	}
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return nil, nil, err
	}
	r := loadVitalsRules(s.dataDir())
	row, err := readVitals(tx, user)
	if err != nil {
		return nil, nil, err
	}
	t := unixSeconds(now)
	air := s.catalog.scene.temperature(place, now)
	advance(r, &row.state, row.condition, t, &air)
	row.state.energy, row.state.hunger, row.state.comfort = 1, 1, 1
	report := ptr(t)
	if row.reportAt != nil {
		report = ptr(max(t, *row.reportAt))
	}
	if err = saveVitals(tx, user, row.state, anchorAt(row.condition, t), row.report, report); err != nil {
		return nil, nil, err
	}
	if _, err = tx.Exec(`INSERT INTO kitchen_meals(userid,kitchen_id,game_day,at) VALUES(?,?,?,?)
        ON CONFLICT(userid) DO UPDATE SET kitchen_id=excluded.kitchen_id,game_day=excluded.game_day,at=excluded.at`, user, kitchen, day, t); err != nil {
		return nil, nil, err
	}
	return []byte{0}, []serverPush{vitalsPush(row.state, now)}, tx.Commit()
}

type foodEntry struct {
	Edible bool `json:"edible"`
	Kind   int  `json:"kind"`
}

type foodEffect struct {
	Energy  *float64 `json:"energy_delta"`
	Hunger  *float64 `json:"hunger_delta"`
	Comfort *float64 `json:"comfort_delta"`
	Cure    *bool    `json:"cure"`
}

type foodRules struct {
	Schema    int                   `json:"schema_version"`
	Effects   map[string]foodEffect `json:"effects"`
	Overrides map[string]foodEffect `json:"overrides"`
	Items     map[string]foodEntry  `json:"items"`
}

// foodPolicy is vitals.food_policy: the native kind and local effect.
func (s *service) foodPolicy(item string) (int, foodEffect, bool, error) {
	raw, err := os.ReadFile(filepath.Join(s.dataDir(), "food_consumption.json"))
	if err != nil {
		return 0, foodEffect{}, false, err
	}
	var r foodRules
	if err = json.Unmarshal(raw, &r); err != nil || r.Schema != 1 {
		return 0, foodEffect{}, false, errors.Join(err, errors.New("unsupported food rules schema"))
	}
	e, ok := r.Items[item]
	kinds := map[int]string{1: "food", 2: "drink", 3: "special"}
	if !ok || !e.Edible || kinds[e.Kind] == "" {
		return 0, foodEffect{}, false, nil
	}
	effect := r.Effects[kinds[e.Kind]]
	if o, ok := r.Overrides[item]; ok {
		if o.Energy != nil {
			effect.Energy = o.Energy
		}
		if o.Hunger != nil {
			effect.Hunger = o.Hunger
		}
		if o.Comfort != nil {
			effect.Comfort = o.Comfort
		}
		if o.Cure != nil {
			effect.Cure = o.Cure
		}
	}
	return e.Kind, effect, true, nil
}

// opError is a native API result the client localizes (RpcOperationError).
type opError struct{ code int }

func (e opError) Error() string { return "RF4 operation rejected" }

// useItem handles 4/8 (container, item): eating or drinking one serving.
// Other usable items are acknowledged without effect until migrated.
func (s *service) useItem(user int64, args []byte, now time.Time) ([]byte, []serverPush, error) {
	ok := append(object(800), 0, 0, 0)
	if len(args) < 24 || args[0] != 2 || args[2] != 0x0d || args[7] != 0x0c {
		return ok, nil, nil
	}
	guid := bytes.Clone(args[8:24])
	// Settle online time, including active drinks, before granting another.
	s.sessionTouch(user)
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	items, err := s.readBackpack(tx, user, false)
	if err != nil {
		return nil, nil, err
	}
	i, found := packIndex(items)[string(guid)]
	if found && i.owned && i.tpl != nil && strings.HasPrefix(i.tpl.ID, "tour_") {
		if offers, err := s.tourOffers(); err == nil {
			for place, rec := range offers {
				if rec.TicketID != i.tpl.ID {
					continue
				}
				// A tour coupon grants (or extends) its water's tour once.
				consumed, d, err := s.redeemTour(tx, user, guid, place, rec, float64(now.UnixNano())/1e9)
				if err != nil {
					return nil, nil, err
				}
				pushes, err := s.tourPushes(tx, user, d)
				if err != nil {
					return nil, nil, err
				}
				if err = tx.Commit(); err != nil {
					return nil, nil, err
				}
				if profile, err := s.profilePush(user); err == nil {
					pushes = append(pushes, profile)
				}
				if consumed {
					return itemReply(nil, nil, [][]byte{guid}), pushes, nil
				}
				return ok, pushes, nil
			}
		}
	}
	if found && i.owned && i.tpl != nil && isTicket(i.tpl.ID) {
		stock, err := loadRigStock(tx, user)
		if err != nil {
			return nil, nil, err
		}
		if r, err := stock.rental(i.guid); err == nil && r.grant == "" {
			reply, pushes, err := s.useTicket(tx, user, i)
			if err != nil {
				return nil, nil, err
			}
			return reply, pushes, tx.Commit()
		}
	}
	if found && i.owned && i.tpl != nil && s.accounts.classes[i.tpl.ID] == 79 {
		// A rod pod's 4/8 asks for its full element with the bite alarm slots.
		el, err := s.parentedElement(tx, user, i, false, nil, nil)
		if err != nil {
			return nil, nil, err
		}
		return append(append(append(object(800), 0), array61([][]byte{el})...), 0), nil, tx.Commit()
	}
	if found && i.tpl != nil && s.accounts.classes[i.tpl.ID] != 26 {
		boxes, err := loadBoxes()
		if err != nil {
			return nil, nil, err
		}
		spec, isBox := boxes[i.tpl.ID]
		if !isBox {
			kits, err := loadKits()
			if err != nil {
				return nil, nil, err
			}
			kit, isKit := kits[i.tpl.ID]
			if !isKit {
				return ok, nil, nil
			}
			reply, pushes, err := s.openKit(tx, user, i, kit, now.Unix())
			if err != nil {
				return nil, nil, err
			}
			return reply, pushes, tx.Commit()
		}
		reply, pushes, err := s.openBox(tx, user, i, spec, now.Unix())
		if err != nil {
			return nil, nil, err
		}
		return reply, pushes, tx.Commit()
	}
	if !found || i.tpl == nil {
		return ok, nil, nil
	}
	if len(args) != 25 || args[1] != 0 || le.Uint32(args[3:]) != 0 || args[24] > 1 {
		return nil, nil, errors.New("请从背包中使用食物或饮料。")
	}
	kind, effect, edible, err := s.foodPolicy(i.tpl.ID)
	if err != nil {
		return nil, nil, err
	}
	if !edible {
		return nil, nil, errors.New("此物品是烹调原料，不能直接食用。")
	}
	if i.tpl.Parent > 0 && i.tpl.Parent < len(i.tpl.Raw) && i.tpl.Raw[i.tpl.Parent] != 0 {
		return nil, nil, errors.New("请先将物品放回背包再使用。")
	}
	count := itemUnits(i)
	if i.owned {
		if err = tx.QueryRow("SELECT count FROM inventory WHERE userid=? AND guid=?", user, guid).Scan(&count); err != nil {
			return nil, nil, err
		}
	}
	if count <= 0 {
		return nil, nil, errors.New("食物已用完或此次使用请求无效。")
	}
	row, err := readVitals(tx, user)
	if err != nil {
		return nil, nil, err
	}
	// Drinks and special consumables skip the food satiety gate.
	if kind == 1 && row.state.hunger >= 1.0 {
		return nil, nil, opError{55}
	}
	left := count - 1
	t := unixSeconds(now)
	switch {
	case i.owned && left > 0:
		_, err = tx.Exec("UPDATE inventory SET count=? WHERE userid=? AND guid=?", left, user, guid)
	case i.owned:
		_, err = tx.Exec("DELETE FROM inventory WHERE userid=? AND guid=?", user, guid)
		if err == nil {
			stock, e := loadRigStock(tx, user)
			err = e
			for _, table := range stock.meta {
				if err == nil {
					_, err = tx.Exec("DELETE FROM "+table+" WHERE userid=? AND guid=?", user, guid)
				}
			}
		}
	default:
		_, err = tx.Exec("INSERT INTO template_count(userid,guid,count) VALUES(?,?,?) ON CONFLICT(userid,guid) DO UPDATE SET count=excluded.count", user, guid, left)
		if err == nil && left == 0 {
			_, err = tx.Exec("INSERT OR REPLACE INTO discarded(userid,guid,at) VALUES(?,?,?)", user, guid, int64(t))
		}
	}
	if err != nil {
		return nil, nil, err
	}
	if err = s.grantDrink(tx, user, i.tpl.ID); err != nil {
		return nil, nil, err
	}
	r := loadVitalsRules(s.dataDir())
	advance(r, &row.state, row.condition, t, nil)
	add := func(v *float64, d *float64) {
		if d != nil {
			*v = clamp01(*v + *d)
		} else {
			*v = clamp01(*v)
		}
	}
	add(&row.state.energy, effect.Energy)
	add(&row.state.hunger, effect.Hunger)
	add(&row.state.comfort, effect.Comfort)
	if effect.Cure != nil && *effect.Cure {
		row.state.gclj, row.state.cogb = 0, 0
	}
	if err = saveVitals(tx, user, row.state, anchorAt(row.condition, t), row.report, row.reportAt); err != nil {
		return nil, nil, err
	}
	if _, err = recordItemCounter(tx, user, "eat", i.tpl.ID); err != nil {
		return nil, nil, err
	}
	reply := append(object(800), 0, 0)
	if left > 0 {
		after, err := s.readBackpack(tx, user, false)
		if err != nil {
			return nil, nil, err
		}
		el, err := s.inventoryElement(tx, user, packIndex(after)[string(guid)], nil, true)
		if err != nil {
			return nil, nil, err
		}
		reply = append(append(object(800), array61([][]byte{el})...), 0, 0)
	} else {
		reply = append(le.AppendUint16(append(object(800), 0, 0, 6), 1), guid...)
	}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	return reply, []serverPush{vitalsPush(row.state, now)}, nil
}

// recordItemCounter is itemstats.bump for an event without a request ID.
func recordItemCounter(tx *sql.Tx, user int64, kind, item string) (bool, error) {
	id := make([]byte, 16)
	rand.Read(id) // not randomBytes: event IDs never shift a test's item GUIDs
	event := strings.ReplaceAll(string(fmtHex(id)), "-", "")
	if _, err := tx.Exec("INSERT OR IGNORE INTO item_counter_events VALUES(?,?,?,?)", user, kind, event, time.Now().Unix()); err != nil {
		return false, err
	}
	_, err := tx.Exec(`INSERT INTO item_counters(userid,kind,item_id,count) VALUES(?,?,?,1)
        ON CONFLICT(userid,kind,item_id) DO UPDATE SET count=count+1`, user, kind, item)
	return err == nil, err
}

func fmtHex(b []byte) []byte {
	const digits = "0123456789abcdef"
	out := make([]byte, 0, 2*len(b))
	for _, c := range b {
		out = append(out, digits[c>>4], digits[c&15])
	}
	return out
}
