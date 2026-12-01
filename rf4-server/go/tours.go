package main

import (
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"path/filepath"
	"slices"
	"sort"
)

// Fishing tours (rf4state.fishing_tours): a tour gives a water body for a
// span of online time (24 game minutes per real minute, counted from the
// first entry) and separately tracked rental tackle that never leaves it.

const tourSchema = `CREATE TABLE IF NOT EXISTS fishing_tours(
    userid INTEGER NOT NULL, place TEXT NOT NULL, grant_id TEXT NOT NULL, duration_game_minutes INTEGER NOT NULL,
    purchased_at REAL NOT NULL, started_at REAL, expires_at REAL, used_seconds REAL NOT NULL DEFAULT 0, tick_at REAL,
    currency TEXT NOT NULL, price INTEGER NOT NULL, purchase_count INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'purchase', preset_json TEXT NOT NULL DEFAULT '[]', PRIMARY KEY(userid,place));
CREATE TABLE IF NOT EXISTS fishing_tour_redemptions(userid INTEGER NOT NULL, ticket_guid BLOB NOT NULL,
    ticket_id TEXT NOT NULL, place TEXT NOT NULL, grant_id TEXT NOT NULL, redeemed_at REAL NOT NULL,
    PRIMARY KEY(userid,ticket_guid));
CREATE TABLE IF NOT EXISTS fishing_tour_assets(userid INTEGER NOT NULL, place TEXT NOT NULL, grant_id TEXT NOT NULL,
    slot TEXT NOT NULL, asset_guid BLOB NOT NULL, item_id TEXT NOT NULL, count INTEGER NOT NULL, created_at REAL NOT NULL,
    revoked_at REAL, root_slot TEXT NOT NULL, replaceable INTEGER NOT NULL DEFAULT 1, reclaimed_at REAL,
    PRIMARY KEY(userid,asset_guid));
CREATE UNIQUE INDEX IF NOT EXISTS idx_tour_live_slot ON fishing_tour_assets(userid,grant_id,slot) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_tour_assets_place ON fishing_tour_assets(userid,place,revoked_at);
CREATE TABLE IF NOT EXISTS fishing_tour_purchases(userid INTEGER NOT NULL, request_id TEXT NOT NULL,
    place TEXT NOT NULL, currency TEXT NOT NULL, price INTEGER NOT NULL, duration_game_minutes INTEGER NOT NULL,
    grant_id TEXT NOT NULL, purchased_at REAL NOT NULL, PRIMARY KEY(userid,request_id));`

const gameMinutesPerRealMinute = 24

type tourSpec struct {
	Slot   string `json:"slot"`
	ItemID string `json:"item_id"`
	Count  int64  `json:"count"`
}

type tourPreset struct {
	RodSlot  string `json:"rod_slot"`
	LineSlot string `json:"line_slot"`
	ReelSlot string `json:"reel_slot"`
	RigType  int    `json:"rig_type"`
	RigName  string `json:"rig_name"`
	Mount    *int   `json:"mount"`
	Comps    []struct {
		Class int    `json:"class"`
		Slot  string `json:"slot"`
		Pos   int    `json:"pos"`
	} `json:"comps"`
}

type tourOffer struct {
	TicketID string       `json:"ticket_id"`
	Duration int64        `json:"duration_game_minutes"`
	Silver   int64        `json:"silver_cents"`
	Gold     int64        `json:"gold"`
	Rentals  []tourSpec   `json:"rental_items"`
	Rigs     []tourPreset `json:"rigs"`
}

// tourOffers is data/fishing_tours.json: the place's ticket, price and
// rental preset (fishing_tours.load_rules).
func (s *service) tourOffers() (map[string]tourOffer, error) {
	var raw struct {
		Schema int `json:"schema_version"`
		Tours  map[string]tourOffer
	}
	if err := readJSON(filepath.Dir(s.catalog.dir), "fishing_tours.json", &raw); err != nil {
		return nil, err
	}
	if raw.Schema != 1 || raw.Tours == nil {
		return nil, errors.New("invalid fishing-tour configuration")
	}
	for _, rec := range raw.Tours {
		for _, v := range []int64{rec.Silver, rec.Gold, rec.Duration} {
			if v <= 0 || v > math.MaxInt32 {
				return nil, errors.New("invalid fishing-tour offer")
			}
		}
		if s.catalog.backpack.Factory[rec.TicketID] == nil {
			return nil, errors.New("unsupported fishing-tour ticket")
		}
		for _, spec := range rec.Rentals {
			if s.catalog.backpack.Factory[spec.ItemID] == nil {
				return nil, errors.New("invalid fishing-tour rental item")
			}
		}
	}
	return raw.Tours, nil
}

func tourSeconds(duration int64) float64 { return float64(duration) * 60 / gameMinutesPerRealMinute }

// tourView is _view: the time left and whether the tour waits for its
// first entry, runs or is over.
type tourView struct {
	place, grant, currency, source string
	duration, purchases, remaining int64
	started                        bool
	used, seconds                  float64
	presetJSON                     string
}

func (v *tourView) available() bool { return v != nil && v.remaining > 0 }
func (v *tourView) active() bool    { return v.available() && v.started }

func tourRow(tx *sql.Tx, user int64, place string) (*tourView, error) {
	v := &tourView{place: place}
	var started sql.NullFloat64
	err := tx.QueryRow(`SELECT grant_id,duration_game_minutes,started_at,used_seconds,currency,purchase_count,source,preset_json
        FROM fishing_tours WHERE userid=? AND place=?`, user, place).Scan(&v.grant, &v.duration, &started, &v.used, &v.currency, &v.purchases, &v.source, &v.presetJSON)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	v.started = started.Valid
	total := tourSeconds(v.duration)
	v.seconds = max(0, total-max(0, v.used))
	v.remaining = min(v.duration, int64(math.Ceil(v.seconds*gameMinutesPerRealMinute/60)))
	return v, nil
}

// tourEntitlements lists the account's tours, by place.
func tourEntitlements(tx *sql.Tx, user int64, includeExpired bool) ([]*tourView, error) {
	rows, err := tx.Query("SELECT place FROM fishing_tours WHERE userid=? ORDER BY place", user)
	if err != nil {
		return nil, err
	}
	var places []string
	for rows.Next() {
		var p string
		if err = rows.Scan(&p); err != nil {
			rows.Close()
			return nil, err
		}
		places = append(places, p)
	}
	rows.Close()
	var out []*tourView
	for _, p := range places {
		v, err := tourRow(tx, user, p)
		if err != nil {
			return nil, err
		}
		if v != nil && (includeExpired || v.available()) {
			out = append(out, v)
		}
	}
	return out, nil
}

// tourDelta is what a tour change did to the backpack and rigs.
type tourDelta struct {
	added, removed, rods [][]byte
}

func (d *tourDelta) merge(o tourDelta) {
	d.added = append(d.added, o.added...)
	d.removed = append(d.removed, o.removed...)
	d.rods = append(d.rods, o.rods...)
}

// grantTourAssets creates the preset's missing rental slots of an active tour.
func (s *service) grantTourAssets(tx *sql.Tx, user int64, place string, specs []tourSpec, now float64) ([][]byte, map[string][]byte, error) {
	v, err := tourRow(tx, user, place)
	if err != nil {
		return nil, nil, err
	}
	if !v.active() {
		return nil, nil, errors.New("rental equipment requires an active tour")
	}
	lengths := s.lineLengths()
	var added [][]byte
	slots := map[string][]byte{}
	for _, spec := range specs {
		var exists bool
		if err = tx.QueryRow("SELECT EXISTS(SELECT 1 FROM fishing_tour_assets WHERE userid=? AND grant_id=? AND slot=? AND revoked_at IS NULL)",
			user, v.grant, spec.Slot).Scan(&exists); err != nil {
			return nil, nil, err
		}
		if exists {
			continue
		}
		g := randomBytes(16)
		count := max(1, spec.Count)
		if m := lengths[spec.ItemID]; m > 0 {
			count = m // a line's quantity is its factory length
		}
		if _, err = tx.Exec("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,0,?,?)", user, g, spec.ItemID, count, int64(now)); err != nil {
			return nil, nil, err
		}
		if _, err = tx.Exec(`INSERT INTO fishing_tour_assets(userid,place,grant_id,slot,asset_guid,item_id,count,created_at,root_slot)
            VALUES(?,?,?,?,?,?,?,?,?)`, user, place, v.grant, spec.Slot, g, spec.ItemID, count, now, spec.Slot); err != nil {
			return nil, nil, err
		}
		added = append(added, g)
		slots[spec.Slot] = g
	}
	return added, slots, nil
}

// lineLengths is data/line_defs.json: each line's factory length (metres).
func (s *service) lineLengths() map[string]int64 {
	var raw struct {
		Items map[string]struct{ M float64 }
	}
	out := map[string]int64{}
	if readJSON(filepath.Dir(s.catalog.dir), "line_defs.json", &raw) == nil {
		for k, v := range raw.Items {
			out[k] = int64(v.M)
		}
	}
	return out
}

// removeTourAssets takes rental pieces out of the backpack, wear, slots,
// the held rod and every rig, revoking them unless kept as refill roots.
func removeTourAssets(tx *sql.Tx, user int64, guids [][]byte, keep map[string]bool, now float64) (tourDelta, error) {
	var d tourDelta
	if len(guids) == 0 {
		return d, nil
	}
	stock, err := loadRigStock(tx, user)
	if err != nil {
		return d, err
	}
	hexes := map[string]bool{}
	for _, g := range guids {
		for _, q := range []string{"DELETE FROM inventory WHERE userid=? AND guid=?", "DELETE FROM item_wear WHERE userid=? AND owner_guid=?",
			"DELETE FROM held_rod WHERE userid=? AND guid=?", "DELETE FROM rod_rigs WHERE userid=? AND rod_guid=?"} {
			if _, err = tx.Exec(q, user, g); err != nil {
				return d, err
			}
		}
		for _, t := range stock.meta {
			if _, err = tx.Exec("DELETE FROM "+t+" WHERE userid=? AND guid=?", user, g); err != nil {
				return d, err
			}
		}
		if _, err = tx.Exec("UPDATE equipment_slots SET guid=NULL,at=? WHERE userid=? AND guid=?", int64(now), user, g); err != nil {
			return d, err
		}
		if _, err = tx.Exec("UPDATE lure_hooks SET hook_guid=X'',hook_item='',at=? WHERE userid=? AND hook_guid=?", int64(now), user, g); err != nil {
			return d, err
		}
		if !keep[string(g)] {
			if _, err = tx.Exec("UPDATE fishing_tour_assets SET revoked_at=? WHERE userid=? AND asset_guid=?", now, user, g); err != nil {
				return d, err
			}
		}
		hexes[hex.EncodeToString(g)] = true
	}
	rows, err := tx.Query("SELECT rod_guid,comps,extra FROM rod_rigs WHERE userid=?", user)
	if err != nil {
		return d, err
	}
	type rig struct {
		rod          []byte
		comps, extra string
	}
	var rigs []rig
	for rows.Next() {
		var r rig
		if err = rows.Scan(&r.rod, &r.comps, &r.extra); err != nil {
			rows.Close()
			return d, err
		}
		rigs = append(rigs, r)
	}
	rows.Close()
	for _, r := range rigs {
		var comps [][]any
		var extra map[string]any
		if json.Unmarshal([]byte(r.comps), &comps) != nil || json.Unmarshal([]byte(r.extra), &extra) != nil || extra == nil {
			continue
		}
		kept := comps[:0:0]
		for _, c := range comps {
			if id, ok := c[1].(string); len(c) >= 2 && ok && hexes[id] {
				continue
			}
			kept = append(kept, c)
		}
		dirty := len(kept) != len(comps)
		for _, key := range []string{"line", "reel"} {
			if id, ok := extra[key].(string); ok && hexes[id] {
				extra[key], dirty = nil, true
			}
		}
		if !dirty {
			continue
		}
		c, _ := json.Marshal(kept)
		e, _ := json.Marshal(extra)
		if _, err = tx.Exec("UPDATE rod_rigs SET comps=?,extra=?,at=? WHERE userid=? AND rod_guid=?", string(c), string(e), int64(now), user, r.rod); err != nil {
			return d, err
		}
		d.rods = append(d.rods, r.rod)
	}
	d.removed = append(d.removed, guids...)
	return d, nil
}

// liveTourAssets are the unrevoked rental pieces matching a condition.
func liveTourAssets(tx *sql.Tx, query string, args ...any) ([][]byte, error) {
	rows, err := tx.Query(query, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out [][]byte
	for rows.Next() {
		var g []byte
		if err = rows.Scan(&g); err != nil {
			return nil, err
		}
		out = append(out, g)
	}
	return out, rows.Err()
}

// expireTours (_expire) reclaims every rental of a tour whose time is spent.
func expireTours(tx *sql.Tx, user int64, now float64, place string) (tourDelta, error) {
	q := `SELECT a.asset_guid FROM fishing_tour_assets a JOIN fishing_tours t ON a.userid=t.userid AND a.place=t.place AND a.grant_id=t.grant_id
        WHERE a.userid=? AND a.revoked_at IS NULL AND t.started_at IS NOT NULL AND t.used_seconds>=t.duration_game_minutes*?`
	args := []any{user, 60.0 / gameMinutesPerRealMinute}
	if place != "" {
		q += " AND a.place=?"
		args = append(args, place)
	}
	guids, err := liveTourAssets(tx, q, args...)
	if err != nil {
		return tourDelta{}, err
	}
	return removeTourAssets(tx, user, guids, nil, now)
}

// enterTour (enter_in_transaction): the first entry starts the clock and
// hands out the preset; every later entry hands out fresh pieces.
func (s *service) enterTour(tx *sql.Tx, user int64, place string, now float64, offer *tourOffer) (bool, tourDelta, error) {
	var d tourDelta
	v, err := tourRow(tx, user, place)
	if err != nil || !v.available() {
		return false, d, err
	}
	first := !v.started
	if first {
		if _, err = tx.Exec("UPDATE fishing_tours SET started_at=?,expires_at=?,used_seconds=0,tick_at=? WHERE userid=? AND place=?",
			now, now+tourSeconds(v.duration), now, user, place); err != nil {
			return false, d, err
		}
	}
	var preset []tourSpec
	_ = json.Unmarshal([]byte(v.presetJSON), &preset)
	if first && offer != nil && len(offer.Rentals) > 0 && len(preset) == 0 {
		preset = offer.Rentals
		raw, _ := json.Marshal(preset)
		if _, err = tx.Exec("UPDATE fishing_tours SET preset_json=? WHERE userid=? AND place=?", string(raw), user, place); err != nil {
			return false, d, err
		}
	}
	if !first {
		// Each entry resets the rentals to the preset's initial state.
		guids, err := liveTourAssets(tx, "SELECT asset_guid FROM fishing_tour_assets WHERE userid=? AND place=? AND revoked_at IS NULL", user, place)
		if err != nil {
			return false, d, err
		}
		if d, err = removeTourAssets(tx, user, guids, nil, now); err != nil {
			return false, d, err
		}
	}
	added, _, err := s.grantTourAssets(tx, user, place, preset, now)
	if err != nil {
		return false, d, err
	}
	d.added = append(d.added, added...)
	return true, d, nil
}

// reclaimTour takes back a running tour's rentals when the player leaves.
func reclaimTour(tx *sql.Tx, user int64, place string, now float64) (tourDelta, error) {
	guids, err := liveTourAssets(tx, `SELECT a.asset_guid FROM fishing_tour_assets a JOIN fishing_tours t
        ON t.userid=a.userid AND t.place=a.place AND t.grant_id=a.grant_id
        WHERE a.userid=? AND a.place=? AND a.revoked_at IS NULL AND t.started_at IS NOT NULL AND t.used_seconds<t.duration_game_minutes*?`,
		user, place, 60.0/gameMinutesPerRealMinute)
	if err != nil {
		return tourDelta{}, err
	}
	return removeTourAssets(tx, user, guids, nil, now)
}

// grantTour (_grant) starts a new, not yet entered tour.
func grantTour(tx *sql.Tx, user int64, place string, duration int64, currency string, price int64, now float64, specs []tourSpec, purchases int64, source string) error {
	raw, _ := json.Marshal(specs)
	if specs == nil {
		raw = []byte("[]")
	}
	_, err := tx.Exec(`INSERT INTO fishing_tours(userid,place,grant_id,duration_game_minutes,purchased_at,started_at,expires_at,
        used_seconds,tick_at,currency,price,preset_json,purchase_count,source) VALUES(?,?,?,?,?,NULL,NULL,0,NULL,?,?,?,?,?)
        ON CONFLICT(userid,place) DO UPDATE SET grant_id=excluded.grant_id,duration_game_minutes=excluded.duration_game_minutes,
        purchased_at=excluded.purchased_at,started_at=NULL,expires_at=NULL,used_seconds=0,tick_at=NULL,currency=excluded.currency,
        price=excluded.price,preset_json=excluded.preset_json,purchase_count=excluded.purchase_count,source=excluded.source`,
		user, place, hex.EncodeToString(randomBytes(16)), duration, now, currency, price, string(raw), purchases, source)
	return err
}

var errTourLimit = errors.New("此水域的钓鱼之旅最多购买三次。")

// purchaseTour (purchase): up to three purchases per place; a running tour
// is extended, otherwise a new one waits for its first entry.
func (s *service) purchaseTour(tx *sql.Tx, user int64, place string, gold bool, quote int64, now float64) (tourDelta, error) {
	var d tourDelta
	offers, err := s.tourOffers()
	if err != nil {
		return d, err
	}
	rec, ok := offers[place]
	if !ok {
		return d, errors.New("钓鱼之旅购买参数无效。")
	}
	price, column := rec.Silver, "money"
	if gold {
		price, column = rec.Gold, "gold"
	}
	if quote != price {
		return d, errors.New("价格已变化，请重新打开购买窗口。")
	}
	var balance int64
	if err = tx.QueryRow("SELECT "+column+" FROM accounts WHERE userid=?", user).Scan(&balance); err != nil {
		return d, err
	}
	current, err := tourRow(tx, user, place)
	if err != nil {
		return d, err
	}
	count := int64(0)
	if current != nil {
		count = current.purchases
	}
	if count >= 3 {
		return d, errTourLimit
	}
	if balance < price {
		return d, errors.New("余额不足，无法购买钓鱼之旅。")
	}
	if current.available() && current.duration+rec.Duration > math.MaxInt32 {
		return d, errors.New("钓鱼之旅购买参数无效。")
	}
	if d, err = expireTours(tx, user, now, place); err != nil {
		return d, err
	}
	if _, err = tx.Exec("UPDATE accounts SET "+column+"="+column+"-? WHERE userid=?", price, user); err != nil {
		return d, err
	}
	if current.available() {
		_, err = tx.Exec(`UPDATE fishing_tours SET duration_game_minutes=duration_game_minutes+?,
            expires_at=CASE WHEN expires_at IS NULL THEN NULL ELSE expires_at+? END,
            purchase_count=purchase_count+1,currency=?,price=?,source='purchase' WHERE userid=? AND place=?`,
			rec.Duration, tourSeconds(rec.Duration), column, price, user, place)
	} else {
		err = grantTour(tx, user, place, rec.Duration, column, price, now, rec.Rentals, count+1, "purchase")
	}
	return d, err
}

// redeemTour (redeem): a tour coupon in the backpack grants or extends its
// place's tour once; it does not count toward the three purchases.
func (s *service) redeemTour(tx *sql.Tx, user int64, coupon []byte, place string, rec tourOffer, now float64) (bool, tourDelta, error) {
	var d tourDelta
	var oldPlace, oldTicket string
	err := tx.QueryRow("SELECT place,ticket_id FROM fishing_tour_redemptions WHERE userid=? AND ticket_guid=?", user, coupon).Scan(&oldPlace, &oldTicket)
	if err == nil {
		if oldPlace == place && oldTicket == rec.TicketID {
			return false, d, nil // already redeemed: nothing more is consumed
		}
		return false, d, errors.New("钓鱼之旅兑换券无效或已经使用。")
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return false, d, err
	}
	var id string
	var count, usedAt int64
	if err = tx.QueryRow("SELECT item_id,count,used_at FROM inventory WHERE userid=? AND guid=?", user, coupon).Scan(&id, &count, &usedAt); err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			return false, d, errors.New("钓鱼之旅兑换券无效或已经使用。")
		}
		return false, d, err
	}
	if id != rec.TicketID || count != 1 || usedAt != 0 {
		return false, d, errors.New("钓鱼之旅兑换券无效或已经使用。")
	}
	current, err := tourRow(tx, user, place)
	if err != nil {
		return false, d, err
	}
	if current.available() && current.duration+rec.Duration > math.MaxInt32 {
		return false, d, errors.New("钓鱼之旅兑换券无效或已经使用。")
	}
	if d, err = expireTours(tx, user, now, place); err != nil {
		return false, d, err
	}
	if _, err = tx.Exec("DELETE FROM inventory WHERE userid=? AND guid=?", user, coupon); err != nil {
		return false, d, err
	}
	stock, err := loadRigStock(tx, user)
	if err != nil {
		return false, d, err
	}
	for _, t := range stock.meta {
		if _, err = tx.Exec("DELETE FROM "+t+" WHERE userid=? AND guid=?", user, coupon); err != nil {
			return false, d, err
		}
	}
	grant := ""
	if current.available() {
		_, err = tx.Exec(`UPDATE fishing_tours SET duration_game_minutes=duration_game_minutes+?,
            expires_at=CASE WHEN expires_at IS NULL THEN NULL ELSE expires_at+? END,source='coupon' WHERE userid=? AND place=?`,
			rec.Duration, tourSeconds(rec.Duration), user, place)
		grant = current.grant
	} else {
		purchases := int64(0)
		if current != nil {
			purchases = current.purchases
		}
		err = grantTour(tx, user, place, rec.Duration, "coupon", 0, now, rec.Rentals, purchases, "coupon")
	}
	if err != nil {
		return false, d, err
	}
	if grant == "" {
		if err = tx.QueryRow("SELECT grant_id FROM fishing_tours WHERE userid=? AND place=?", user, place).Scan(&grant); err != nil {
			return false, d, err
		}
	}
	_, err = tx.Exec("INSERT INTO fishing_tour_redemptions VALUES(?,?,?,?,?,?)", user, coupon, rec.TicketID, place, grant, now)
	return true, d, err
}

// tickTours (begin_session / tick): running tours count the session's
// online seconds; a new session restarts the anchor so offline time is free.
func tickTours(tx *sql.Tx, user int64, now float64, begin bool) error {
	if begin {
		_, err := tx.Exec("UPDATE fishing_tours SET tick_at=? WHERE userid=? AND started_at IS NOT NULL", now, user)
		return err
	}
	rows, err := tx.Query(`SELECT place,duration_game_minutes,used_seconds,tick_at FROM fishing_tours
        WHERE userid=? AND started_at IS NOT NULL`, user)
	if err != nil {
		return err
	}
	type live struct {
		place    string
		duration int64
		used     float64
		tick     sql.NullFloat64
	}
	var list []live
	for rows.Next() {
		var l live
		if err = rows.Scan(&l.place, &l.duration, &l.used, &l.tick); err != nil {
			rows.Close()
			return err
		}
		if l.used < tourSeconds(l.duration) {
			list = append(list, l)
		}
	}
	rows.Close()
	for _, l := range list {
		switch {
		case !l.tick.Valid:
			_, err = tx.Exec("UPDATE fishing_tours SET tick_at=? WHERE userid=? AND place=?", now, user, l.place)
		case now > l.tick.Float64:
			used := min(tourSeconds(l.duration), l.used+now-l.tick.Float64)
			_, err = tx.Exec("UPDATE fishing_tours SET used_seconds=?,tick_at=? WHERE userid=? AND place=?", used, now, user, l.place)
		}
		if err != nil {
			return err
		}
	}
	return nil
}

// replaceTourAssets (_replace_missing): lost or broken rentals of the running
// tour come back; healthy split parts keep counting toward their quota.
func (s *service) replaceTourAssets(tx *sql.Tx, user int64, place string, now float64) (tourDelta, error) {
	var d tourDelta
	v, err := tourRow(tx, user, place)
	if err != nil || !v.active() {
		return d, err
	}
	type asset struct {
		guid             []byte
		slot, root, item string
		count            int64
	}
	scan := func(q string, args ...any) ([]asset, error) {
		rows, err := tx.Query(q, args...)
		if err != nil {
			return nil, err
		}
		defer rows.Close()
		var out []asset
		for rows.Next() {
			var a asset
			if err = rows.Scan(&a.guid, &a.slot, &a.root, &a.item, &a.count); err != nil {
				return nil, err
			}
			out = append(out, a)
		}
		return out, rows.Err()
	}
	missing, err := scan(`SELECT asset_guid,slot,root_slot,item_id,count FROM fishing_tour_assets a WHERE userid=? AND grant_id=?
        AND revoked_at IS NULL AND replaceable=1 AND (NOT EXISTS(SELECT 1 FROM inventory i WHERE i.userid=a.userid AND i.guid=a.asset_guid AND i.count>0)
        OR EXISTS(SELECT 1 FROM item_wear w WHERE w.userid=a.userid AND w.owner_guid=a.asset_guid AND w.broken<>0))`, user, v.grant)
	if err != nil {
		return d, err
	}
	var cleanup [][]byte
	var specs []tourSpec
	quotas := map[string]int64{}
	keep := map[string]bool{}
	for _, row := range missing {
		children, err := scan(`SELECT asset_guid,slot,root_slot,item_id,count FROM fishing_tour_assets a WHERE userid=? AND grant_id=?
            AND root_slot=? AND revoked_at IS NULL AND replaceable=0`, user, v.grant, row.root)
		if err != nil {
			return d, err
		}
		healthy := int64(0)
		for _, c := range children {
			var have int64
			var broken bool
			_ = tx.QueryRow("SELECT count FROM inventory WHERE userid=? AND guid=? AND item_id=?", user, c.guid, c.item).Scan(&have)
			_ = tx.QueryRow("SELECT EXISTS(SELECT 1 FROM item_wear WHERE userid=? AND owner_guid=? AND broken<>0)", user, c.guid).Scan(&broken)
			if have > 0 && !broken {
				healthy += have
			} else {
				cleanup = append(cleanup, c.guid)
			}
		}
		needed := max(0, row.count-healthy)
		var inInventory bool
		if err = tx.QueryRow("SELECT EXISTS(SELECT 1 FROM inventory WHERE userid=? AND guid=?)", user, row.guid).Scan(&inInventory); err != nil {
			return d, err
		}
		if needed > 0 {
			cleanup = append(cleanup, row.guid)
			quotas[row.slot] = row.count
			specs = append(specs, tourSpec{Slot: row.slot, ItemID: row.item, Count: needed})
		} else if inInventory {
			cleanup = append(cleanup, row.guid)
			keep[string(row.guid)] = true
		}
	}
	if d, err = removeTourAssets(tx, user, cleanup, keep, now); err != nil {
		return d, err
	}
	added, slots, err := s.grantTourAssets(tx, user, place, specs, now)
	if err != nil {
		return d, err
	}
	for slot, g := range slots {
		if _, err = tx.Exec("UPDATE fishing_tour_assets SET count=? WHERE userid=? AND asset_guid=?", quotas[slot], user, g); err != nil {
			return d, err
		}
	}
	d.added = append(d.added, added...)
	return d, nil
}

// equipRentals (fishing_tours.equip_rentals) mounts the preset rig on a
// rental rod that has none yet, from the tour's own unmounted pieces.
func (s *service) equipRentals(tx *sql.Tx, user int64, place string, rec tourOffer, now float64) ([][]byte, error) {
	v, err := tourRow(tx, user, place)
	if err != nil || !v.available() {
		return nil, err
	}
	rows, err := tx.Query(`SELECT a.slot,a.asset_guid,a.item_id,i.count FROM fishing_tour_assets a
        JOIN inventory i ON i.userid=a.userid AND i.guid=a.asset_guid AND i.item_id=a.item_id
        WHERE a.userid=? AND a.place=? AND a.grant_id=? AND a.revoked_at IS NULL AND i.count>0`, user, place, v.grant)
	if err != nil {
		return nil, err
	}
	type piece struct {
		guid  []byte
		item  string
		count int64
	}
	assets := map[string]piece{}
	for rows.Next() {
		var slot string
		var p piece
		if err = rows.Scan(&slot, &p.guid, &p.item, &p.count); err != nil {
			rows.Close()
			return nil, err
		}
		assets[slot] = p
	}
	rows.Close()
	occupied, rods := map[string]bool{}, map[string]bool{}
	rigRows, err := tx.Query("SELECT rod_guid,comps,extra FROM rod_rigs WHERE userid=?", user)
	if err != nil {
		return nil, err
	}
	for rigRows.Next() {
		var rod []byte
		var comps, extra string
		if err = rigRows.Scan(&rod, &comps, &extra); err != nil {
			rigRows.Close()
			return nil, err
		}
		rods[string(rod)] = true
		var cs [][]any
		var ex map[string]any
		if json.Unmarshal([]byte(comps), &cs) != nil || json.Unmarshal([]byte(extra), &ex) != nil {
			rigRows.Close()
			return nil, nil // an unreadable rig cannot release its parts
		}
		for _, c := range cs {
			if len(c) == 3 {
				occupied[fmt.Sprint(c[1])] = true
			}
		}
		for _, k := range []string{"line", "reel"} {
			if id, ok := ex[k].(string); ok {
				occupied[id] = true
			}
		}
	}
	rigRows.Close()
	lengths := s.lineLengths()
	var changed [][]byte
	for _, p := range rec.Rigs {
		slots := []string{p.RodSlot, p.LineSlot, p.ReelSlot}
		for _, c := range p.Comps {
			slots = append(slots, c.Slot)
		}
		seen := map[string]bool{}
		ok := true
		for _, sl := range slots {
			a, found := assets[sl]
			if seen[sl] || !found || a.count != 1 && lengths[a.item] == 0 {
				ok = false
			}
			seen[sl] = true
		}
		if !ok || rods[string(assets[p.RodSlot].guid)] {
			continue
		}
		for _, sl := range slots[1:] {
			ok = ok && !occupied[hex.EncodeToString(assets[sl].guid)]
		}
		expected := []struct {
			slot  string
			class int
		}{{p.RodSlot, 3}, {p.LineSlot, 11}, {p.ReelSlot, 6}}
		for _, c := range p.Comps {
			expected = append(expected, struct {
				slot  string
				class int
			}{c.Slot, c.Class})
		}
		for _, e := range expected {
			ok = ok && s.accounts.classes[assets[e.slot].item] == e.class
		}
		if !ok {
			continue
		}
		comps := make([][]any, 0, len(p.Comps))
		for _, c := range p.Comps {
			comps = append(comps, []any{c.Class, hex.EncodeToString(assets[c.Slot].guid), c.Pos})
		}
		extra := map[string]any{"line": hex.EncodeToString(assets[p.LineSlot].guid), "reel": hex.EncodeToString(assets[p.ReelSlot].guid)}
		if p.Mount != nil {
			extra["mount"] = *p.Mount
		}
		c, _ := json.Marshal(comps)
		e, _ := json.Marshal(extra)
		rod := assets[p.RodSlot].guid
		if _, err = tx.Exec("INSERT INTO rod_rigs(userid,rod_guid,rig_type,rig_name,comps,extra,at) VALUES(?,?,?,?,?,?,?)",
			user, rod, p.RigType, p.RigName, string(c), string(e), int64(now)); err != nil {
			return nil, err
		}
		rods[string(rod)] = true
		for _, sl := range slots[1:] {
			occupied[hex.EncodeToString(assets[sl].guid)] = true
		}
		changed = append(changed, rod)
	}
	return changed, nil
}

// tourPushes are the backpack updates of a tour change: removed pieces
// leave (4/21), new pieces and changed rods are pushed (4/22).
func (s *service) tourPushes(tx *sql.Tx, user int64, d tourDelta) ([]serverPush, error) {
	var pushes []serverPush
	if len(d.removed) > 0 {
		ids := le.AppendUint16([]byte{3, 3, '5', '2', '4', 1, 0, 6}, uint16(len(d.removed)))
		for _, g := range d.removed {
			ids = append(ids, g...)
		}
		pushes = append(pushes, serverPush{4, 21, append(ids, 1)})
	}
	var refresh []string
	for _, g := range append(append([][]byte(nil), d.added...), d.rods...) {
		if !slices.Contains(refresh, string(g)) {
			refresh = append(refresh, string(g))
		}
	}
	if len(refresh) > 0 {
		push, err := s.elementsPush(tx, user, refresh)
		if err != nil {
			return nil, err
		}
		pushes = append(pushes, push)
	}
	return pushes, nil
}

// enterPlace is the tour part of travel.enter: entering a tour's water
// starts or refreshes it (free entry), leaving another one reclaims its
// rentals, and the preset rig goes on a fresh rental rod.
func (s *service) enterPlace(tx *sql.Tx, user int64, from, to string, now float64) (bool, tourDelta, error) {
	var d tourDelta
	offers, err := s.tourOffers()
	if err != nil {
		offers = nil // without the configuration no tour hands out tackle
	}
	var offer *tourOffer
	if o, ok := offers[to]; ok {
		offer = &o
	}
	access, entered, err := s.enterTour(tx, user, to, now, offer)
	if err != nil {
		return false, d, err
	}
	d.merge(entered)
	if from != "" && from != to {
		left, err := reclaimTour(tx, user, from, now)
		if err != nil {
			return false, d, err
		}
		d.merge(left)
	}
	if access && offer != nil {
		rods, err := s.equipRentals(tx, user, to, *offer, now)
		if err != nil {
			return false, d, err
		}
		d.rods = append(d.rods, rods...)
	}
	return access, d, nil
}

// maintainTours is handlers._maintain_tours on the heartbeat: running tours
// count online time; spent ones give their tackle back; lost or broken
// rentals at the current map come back. profile reports that the profile's
// tours or access changed.
func (s *service) maintainTours(user int64, begin bool, had []string) (pushes []serverPush, live []string, profile bool, err error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, had, false, err
	}
	defer tx.Rollback()
	now := float64(stateNow().UnixNano()) / 1e9
	if err = tickTours(tx, user, now, begin); err != nil {
		return nil, had, false, err
	}
	running, err := tourEntitlements(tx, user, false)
	if err != nil {
		return nil, had, false, err
	}
	d, err := expireTours(tx, user, now, "")
	if err != nil {
		return nil, had, false, err
	}
	if live, err = tourPlaces(tx, user); err != nil {
		return nil, had, false, err
	}
	profile = len(d.removed) > 0 || len(had) > 0 && len(live) == 0 || begin && len(live) > 0
	place, err := placeIn(tx, user)
	if err != nil {
		return nil, had, false, err
	}
	for _, v := range running {
		if v.place != place || !v.active() {
			continue
		}
		replaced, err := s.replaceTourAssets(tx, user, place, now)
		if err != nil {
			return nil, had, false, err
		}
		if len(replaced.added) > 0 {
			if offers, err := s.tourOffers(); err == nil {
				if o, ok := offers[place]; ok {
					rods, err := s.equipRentals(tx, user, place, o, now)
					if err != nil {
						return nil, had, false, err
					}
					replaced.rods = append(replaced.rods, rods...)
				}
			}
		}
		d.merge(replaced)
	}
	if pushes, err = s.tourPushes(tx, user, d); err != nil {
		return nil, had, false, err
	}
	return pushes, live, profile, tx.Commit()
}

// profilePush is 2/1: the whole player profile (rights, tours, activity).
func (s *service) profilePush(user int64) (serverPush, error) {
	b, _, err := s.sceneCall(&sceneSession{}, user, 3, 1, nil, stateNow())
	if err != nil {
		return serverPush{}, err
	}
	return serverPush{2, 1, append(append([]byte{3, 3, '5', '2', '4', 1, 0}, b...), 1)}, nil
}

// travelCall handles 3/33 (house), 3/37 (permanent access) and 3/38
// (fishing tour). 3/37 and 3/38 answer with the profile; 3/33 with void
// while the profile goes out as 2/1.
func (s *service) travelCall(user int64, sub byte, args []byte) ([]byte, []serverPush, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	var charged bool
	var d tourDelta
	if sub == 38 {
		params := typedArgs(args)
		var quote int64
		var ok bool
		if len(params) == 3 {
			switch q := params[2].(type) {
			case int32:
				quote, ok = int64(q), true
			case int64:
				quote, ok = q, true
			}
		}
		place, ok1 := "", false
		gold, ok2 := false, false
		if len(params) == 3 {
			place, ok1 = params[0].(string)
			gold, ok2 = params[1].(bool)
		}
		if !ok || !ok1 || !ok2 {
			return nil, nil, errors.New("钓鱼之旅购买参数无效。")
		}
		if d, err = s.purchaseTour(tx, user, place, gold, quote, float64(stateNow().UnixNano())/1e9); err != nil {
			return nil, nil, err
		}
		charged = true
	} else if charged, err = s.purchaseTravel(tx, user, sub, args); err != nil {
		return nil, nil, err
	}
	pushes, err := s.tourPushes(tx, user, d)
	if err != nil {
		return nil, nil, err
	}
	var money, gold int64
	if err = tx.QueryRow("SELECT money,gold FROM accounts WHERE userid=?", user).Scan(&money, &gold); err != nil {
		return nil, nil, err
	}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	if charged {
		pushes = append([]serverPush{walletPush(money, gold)}, pushes...)
	}
	profile, err := s.profilePush(user)
	if err != nil {
		return nil, nil, err
	}
	if sub == 33 {
		return []byte{0}, append(pushes, profile), nil
	}
	return profile.payload[7 : len(profile.payload)-1], pushes, nil
}

// tourPlaces are the places of the account's available tours.
func tourPlaces(tx *sql.Tx, user int64) ([]string, error) {
	list, err := tourEntitlements(tx, user, false)
	if err != nil {
		return nil, err
	}
	var out []string
	for _, v := range list {
		out = append(out, v.place)
	}
	sort.Strings(out)
	return slices.Compact(out), nil
}
