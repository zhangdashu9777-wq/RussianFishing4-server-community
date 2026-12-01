package main

import (
	"database/sql"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Boat and quad tickets (rf4state.boattickets): a ticket's term counts down
// only while its owner is online; at zero it leaves the backpack. 3/7 is
// the boarding check, 4/8 activates a ticket from the backpack.

const ticketSchema = `CREATE TABLE IF NOT EXISTS boat_ticket_time(userid INTEGER NOT NULL,guid BLOB NOT NULL,
    remaining_seconds INTEGER NOT NULL,PRIMARY KEY(userid,guid));`

//go:embed ticket_data.json
var ticketDataRaw []byte

type ticketData struct {
	Types       map[string]int
	Layout      map[string][2]int // active flag and start minute offsets
	Placeholder hexBytes
}

type hexBytes []byte

func (h *hexBytes) UnmarshalJSON(b []byte) error {
	var s string
	if err := json.Unmarshal(b, &s); err != nil {
		return err
	}
	v, err := hex.DecodeString(s)
	*h = v
	return err
}

var loadTicketData = sync.OnceValues(func() (*ticketData, error) {
	t := &ticketData{}
	return t, json.Unmarshal(ticketDataRaw, t)
})

// The ticket family of each map; maps without their own tickets take the
// generic B-class boat ticket. Amber Lake only rents quads.
var ticketByPlace = map[string]string{
	"level_001_lake":          "ticket_boat_komar_72",
	"level_003_viiveri_lake":  "ticket_boat_vii_72",
	"level_005_volhov":        "ticket_boat_volh_72",
	"level_006_ladoga":        "ticket_boat_ladoga_72",
	"level_008_sura_river":    "ticket_boat_sura_72",
	"level_009_ahtuba":        "ticket_boat_ahtuba_72",
	"level_011_ladoga_02":     "ticket_boat_ladoga_2_72",
	"level_012_north_sea":     "ticket_boat_norw_sea_b_72",
	"level_013_sev_don":       "ticket_boat_donetc_72",
	"level_015_tunguska":      "ticket_boat_tunguska_72",
	"level_019_american_pond": "ticket_boat_losinoe_72",
	"level_014_carp_lake":     "ticket_quad_carp_72",
}

const (
	defaultBoatTicket = "ticket_boat_komar_72"
	ticketVehicleQuad = 4
)

var (
	ticketDurationRE = regexp.MustCompile(`_(?:\d+(?:min)?)$`)
	ticketKindRE     = regexp.MustCompile(`_(?:a|b|fast)$`)
)

// ticketFamily is the map brand: ticket_boat_norw_sea_a_120 -> ticket_boat_norw_sea.
func ticketFamily(id string) string {
	return ticketKindRE.ReplaceAllString(ticketDurationRE.ReplaceAllString(id, ""), "")
}

func isTicket(id string) bool {
	return strings.HasPrefix(id, "ticket_boat") || strings.HasPrefix(id, "ticket_quad")
}

// ticketGameHours is the face value in game hours (24/48/72/120, or 2min).
func ticketGameHours(id string) float64 {
	tail := id[strings.LastIndex(id, "_")+1:]
	if tail == "2min" {
		return 2.0 / 60
	}
	if n, err := strconv.Atoi(tail); err == nil && n >= 0 {
		return float64(n)
	}
	return 24
}

// ticketRules is data/boat_ticket_rules.json: one game day of term is this
// many real online seconds (default an hour), and an expired ticket leaves.
func (s *service) ticketRules() (perDay float64, removes bool) {
	perDay, removes = 3600, true
	var raw map[string]json.RawMessage
	if readJSON(filepath.Dir(s.catalog.dir), "boat_ticket_rules.json", &raw) == nil {
		if v, ok := jsonFloat(raw["real_seconds_per_game_day"]); ok {
			perDay = v
		}
		var on pyTruthy
		if v, ok := raw["expire_removes_item"]; ok {
			_ = on.UnmarshalJSON(v)
			removes = bool(on)
		}
	}
	return max(1, perDay), removes
}

func (s *service) ticketSeconds(id string) int64 {
	perDay, _ := s.ticketRules()
	return max(1, int64(math.RoundToEven(ticketGameHours(id)/24*perDay)))
}

type ticketState struct {
	id                 string
	active, expired    bool
	remaining, seconds int64
}

// ticketStatus is boattickets.state: nil for a non-ticket, foreign or tour
// item. Activation opens the term once; an old used_at without a balance
// gets one full term.
func (s *service) ticketStatus(tx *sql.Tx, user int64, guid []byte, activate bool, now int64) (*ticketState, error) {
	var id string
	var usedAt, count int64
	err := tx.QueryRow("SELECT item_id,used_at,count FROM inventory WHERE userid=? AND guid=?", user, guid).Scan(&id, &usedAt, &count)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil || count <= 0 || !strings.HasPrefix(id, "ticket_boat_") && !strings.HasPrefix(id, "ticket_quad_") {
		return nil, err
	}
	stock, err := loadRigStock(tx, user)
	if err != nil {
		return nil, err
	}
	if r, err := stock.rental(string(guid)); err != nil || r.grant != "" {
		return nil, nil // a tour's ticket follows the tour's own term
	}
	limit := s.ticketSeconds(id)
	var remaining int64
	err = tx.QueryRow("SELECT remaining_seconds FROM boat_ticket_time WHERE userid=? AND guid=?", user, guid).Scan(&remaining)
	old := err == nil
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	active := old || usedAt != 0 || activate
	switch {
	case !old && active:
		if _, err = tx.Exec("INSERT INTO boat_ticket_time VALUES(?,?,?)", user, guid, limit); err != nil {
			return nil, err
		}
		if _, err = tx.Exec("UPDATE inventory SET used_at=? WHERE userid=? AND guid=? AND used_at=0", max(1, now), user, guid); err != nil {
			return nil, err
		}
		remaining = limit
	case old && remaining > limit:
		remaining = limit
		if _, err = tx.Exec("UPDATE boat_ticket_time SET remaining_seconds=? WHERE userid=? AND guid=?", limit, user, guid); err != nil {
			return nil, err
		}
	case !old:
		remaining = limit
	}
	return &ticketState{id: id, active: active, remaining: remaining, seconds: limit, expired: active && remaining <= 0}, nil
}

// elapseTickets counts online time down on every running ticket.
func elapseTickets(tx *sql.Tx, user, seconds int64) error {
	_, err := tx.Exec("UPDATE boat_ticket_time SET remaining_seconds=MAX(0,remaining_seconds-?) WHERE userid=? AND remaining_seconds>0", max(0, seconds), user)
	return err
}

// expireTickets is boattickets.expire: run-out tickets leave the backpack
// (their orphaned balances too); it returns the removed GUIDs.
func (s *service) expireTickets(user int64) ([][]byte, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	rows, err := tx.Query(`SELECT t.guid,coalesce(i.item_id,'') FROM boat_ticket_time t
        LEFT JOIN inventory i ON i.userid=t.userid AND i.guid=t.guid
        WHERE t.userid=? AND (t.remaining_seconds<=0 OR i.guid IS NULL)`, user)
	if err != nil {
		return nil, err
	}
	type due struct {
		guid []byte
		id   string
	}
	var list []due
	for rows.Next() {
		var d due
		if err = rows.Scan(&d.guid, &d.id); err != nil {
			rows.Close()
			return nil, err
		}
		list = append(list, d)
	}
	rows.Close()
	if len(list) == 0 {
		return nil, nil
	}
	_, removes := s.ticketRules()
	stock, err := loadRigStock(tx, user)
	if err != nil {
		return nil, err
	}
	var out [][]byte
	for _, d := range list {
		if _, err = tx.Exec("DELETE FROM boat_ticket_time WHERE userid=? AND guid=?", user, d.guid); err != nil {
			return nil, err
		}
		if d.id == "" || !strings.HasPrefix(d.id, "ticket_boat_") && !strings.HasPrefix(d.id, "ticket_quad_") || !removes {
			continue
		}
		if r, err := stock.rental(string(d.guid)); err != nil || r.grant != "" {
			continue
		}
		if _, err = tx.Exec("DELETE FROM inventory WHERE userid=? AND guid=?", user, d.guid); err != nil {
			return nil, err
		}
		for _, t := range stock.meta {
			if _, err = tx.Exec("DELETE FROM "+t+" WHERE userid=? AND guid=?", user, d.guid); err != nil {
				return nil, err
			}
		}
		out = append(out, d.guid)
	}
	return out, tx.Commit()
}

// ticketAnchor is items.ticket_online_anchor: the client shows a ticket's
// remainder against the account's online clock in game minutes.
func ticketAnchor(tx *sql.Tx, user int64, t *ticketState) (int32, error) {
	var online int64
	if err := tx.QueryRow("SELECT online_seconds FROM player_activity WHERE userid=?", user).Scan(&online); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return 0, err
	}
	duration := ticketGameHours(t.id) / 24 * 1440
	remaining := float64(max(0, t.remaining)) * 24 / 60
	return int32(float64(max(0, online)*24/60) - 1 - (duration - remaining)), nil
}

// setTicket writes a ticket element's active flag and start minute.
func setTicket(i packItem, b []byte, active bool, start int32) error {
	d, err := loadTicketData()
	if err != nil {
		return err
	}
	if at, ok := d.Layout[i.tpl.ID]; ok {
		b[at[0]] = 0
		if active {
			b[at[0]] = 1
		}
		le.PutUint32(b[at[1]:], uint32(start))
	}
	return nil
}

// renderTicket shows an owned ticket unused, or running with its start.
func (s *service) renderTicket(tx *sql.Tx, user int64, i packItem, b []byte) error {
	if !i.owned || !isTicket(i.tpl.ID) {
		return nil
	}
	var usedAt int64
	if err := tx.QueryRow("SELECT used_at FROM inventory WHERE userid=? AND guid=?", user, []byte(i.guid)).Scan(&usedAt); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return err
	}
	t, err := s.ticketStatus(tx, user, []byte(i.guid), false, time.Now().Unix())
	if err != nil {
		return err
	}
	active, start := usedAt != 0, int32(0)
	if t != nil {
		if active = t.active; active {
			if start, err = ticketAnchor(tx, user, t); err != nil {
				return err
			}
		}
	}
	return setTicket(i, b, active, start)
}

// ticketRows is _boat_ticket_rows: the backpack's unexpired tickets of this
// map's family and of the requested vehicle, oldest first.
func (s *service) ticketRows(tx *sql.Tx, user int64, kind *int) ([]packItem, error) {
	d, err := loadTicketData()
	if err != nil {
		return nil, err
	}
	place, err := placeIn(tx, user)
	if err != nil {
		return nil, err
	}
	want := ticketByPlace[place]
	if want == "" {
		want = defaultBoatTicket
	}
	family := ticketFamily(want)
	items, err := s.readBackpack(tx, user, false)
	if err != nil {
		return nil, err
	}
	var out []packItem
	for _, i := range items {
		if !i.owned || i.tpl == nil || !isTicket(i.tpl.ID) {
			continue
		}
		id := i.tpl.ID
		if kind != nil && *kind == ticketVehicleQuad && !strings.HasPrefix(id, "ticket_quad") ||
			kind != nil && (*kind == 1 || *kind == 2) && !strings.HasPrefix(id, "ticket_boat") {
			continue
		}
		if ticketFamily(id) != family {
			continue
		}
		if t, ok := d.Types[id]; kind != nil && ok && t != *kind {
			continue // A and B boats of one map need their own tickets
		}
		st, err := s.ticketStatus(tx, user, []byte(i.guid), false, time.Now().Unix())
		if err != nil {
			return nil, err
		}
		if st != nil && st.expired {
			continue
		}
		out = append(out, i)
	}
	return out, nil
}

func ticketArgs(args []byte) (kind *int, guid []byte) {
	if len(args) >= 7 && args[0] == 2 && args[2] == 0x0d {
		k := int(int32(le.Uint32(args[3:])))
		kind = &k
	}
	if len(args) >= 24 && args[0] == 2 && args[2] == 0x0d && args[7] == 0x0c {
		for _, v := range args[8:24] {
			if v != 0 {
				return kind, args[8:24]
			}
		}
	}
	return kind, nil
}

// boatTicket handles 3/7 (vehicle type, chosen ticket or empty): a query
// answers with the ticket in use (running) or the newest one (unused), a
// chosen ticket starts its term. Without a fitting ticket the placeholder
// makes the client offer the ticket office at once.
func (s *service) boatTicket(user int64, args []byte) ([]byte, []serverPush, error) {
	kind, wanted := ticketArgs(args)
	if wanted != nil {
		s.sessionTouch(user) // settle online time before a term starts
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	rows, err := s.ticketRows(tx, user, kind)
	if err != nil {
		return nil, nil, err
	}
	var pick *packItem
	if wanted != nil {
		for k := range rows {
			if rows[k].guid == string(wanted) {
				pick = &rows[k]
			}
		}
	} else {
		// A tour's rental ticket comes first: its term is the tour's.
		stock, err := loadRigStock(tx, user)
		if err != nil {
			return nil, nil, err
		}
		for k := len(rows) - 1; k >= 0 && pick == nil; k-- {
			if r, err := stock.rental(rows[k].guid); err == nil && r.grant != "" {
				pick = &rows[k]
			}
		}
		for k := len(rows) - 1; k >= 0 && pick == nil; k-- {
			var usedAt int64
			if err = tx.QueryRow("SELECT used_at FROM inventory WHERE userid=? AND guid=?", user, []byte(rows[k].guid)).Scan(&usedAt); err != nil {
				return nil, nil, err
			}
			if usedAt != 0 {
				pick = &rows[k]
			}
		}
		if pick == nil && len(rows) > 0 {
			pick = &rows[len(rows)-1]
		}
	}
	if pick == nil {
		b, err := s.placeholderTicket()
		if err != nil {
			return nil, nil, err
		}
		return b, nil, tx.Commit()
	}
	el, err := s.parentedElement(tx, user, *pick, false, nil, nil)
	if err != nil {
		return nil, nil, err
	}
	if active, start, rental, err := tourBoatState(tx, user, pick.guid); err != nil || rental {
		if err == nil {
			err = setTicket(*pick, el, active, start)
		}
		if err != nil {
			return nil, nil, err
		}
		return el, nil, tx.Commit()
	}
	t, err := s.ticketStatus(tx, user, []byte(pick.guid), wanted != nil, time.Now().Unix())
	if err != nil {
		return nil, nil, err
	}
	var pushes []serverPush
	switch {
	case wanted == nil && t != nil && t.active && !t.expired:
		start, err := ticketAnchor(tx, user, t)
		if err != nil {
			return nil, nil, err
		}
		err = setTicket(*pick, el, true, start)
		if err != nil {
			return nil, nil, err
		}
	case wanted == nil:
		if err = setTicket(*pick, el, false, 0); err != nil {
			return nil, nil, err
		}
	default:
		if t == nil || t.expired {
			return nil, nil, errors.New("船票已到期或不属于当前账号。")
		}
		start, err := ticketAnchor(tx, user, t)
		if err != nil {
			return nil, nil, err
		}
		if err = setTicket(*pick, el, true, start); err != nil {
			return nil, nil, err
		}
		// 3/7 does not replace the backpack object; refresh it.
		push, err := s.elementsPush(tx, user, []string{pick.guid})
		if err != nil {
			return nil, nil, err
		}
		pushes = append(pushes, push)
	}
	return el, pushes, tx.Commit()
}

// tourBoatState is _tour_boat_state: a tour's rental boat ticket runs while
// the Norwegian Sea tour does, showing at most one 7200-minute segment.
func tourBoatState(tx *sql.Tx, user int64, guid string) (active bool, start int32, rental bool, err error) {
	stock, err := loadRigStock(tx, user)
	if err != nil {
		return false, 0, false, err
	}
	if r, err := stock.rental(guid); err != nil || r.grant == "" {
		return false, 0, false, nil
	}
	v, err := tourRow(tx, user, "level_012_north_sea")
	if err != nil || !v.active() {
		return false, 0, true, err
	}
	var online int64
	if err = tx.QueryRow("SELECT online_seconds FROM player_activity WHERE userid=?", user).Scan(&online); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return false, 0, true, err
	}
	clock := float64(max(0, online)) * 24 / 60
	return true, int32(math.Ceil(clock - 1 - float64(7200-min(7200, v.remaining)))), true, nil
}

// placeholderTicket is the 3/7 reply without a fitting ticket: a B-class
// ticket with a fixed GUID outside every container, which the client cannot
// find, so it offers the ticket office at once.
func (s *service) placeholderTicket() ([]byte, error) {
	d, err := loadTicketData()
	if err != nil {
		return nil, err
	}
	return append([]byte(nil), d.Placeholder...), nil
}

// placeIn is currentPlace inside a transaction.
func placeIn(tx *sql.Tx, user int64) (string, error) {
	var place string
	err := tx.QueryRow("SELECT place FROM last_place WHERE userid=?", user).Scan(&place)
	if errors.Is(err, sql.ErrNoRows) || err == nil && place == "" {
		return defaultPlace, nil
	}
	return place, err
}

// useTicket is the ticket branch of 4/8: a ticket of this map starts its term.
func (s *service) useTicket(tx *sql.Tx, user int64, i packItem) ([]byte, []serverPush, error) {
	rows, err := s.ticketRows(tx, user, nil)
	if err != nil {
		return nil, nil, err
	}
	fits := false
	for _, r := range rows {
		fits = fits || r.guid == i.guid
	}
	if !fits {
		return nil, nil, errors.New("这张票不适用于当前地图或已经到期。")
	}
	t, err := s.ticketStatus(tx, user, []byte(i.guid), true, time.Now().Unix())
	if err != nil {
		return nil, nil, err
	}
	if t == nil || t.expired {
		return nil, nil, errors.New("这张票的租期已经结束，请购买新票。")
	}
	el, err := s.parentedElement(tx, user, i, true, nil, nil)
	if err != nil {
		return nil, nil, err
	}
	reply := append(append(append(object(800), 0), array61([][]byte{el})...), 0)
	return reply, []serverPush{itemsPush([][]byte{el})}, nil
}
