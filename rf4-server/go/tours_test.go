package main

import (
	"database/sql"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"reflect"
	"sort"
	"testing"
	"time"
)

func TestToursMatchBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/tours.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Steps   [][2]any
		States  []any
		Profile string
		T0      float64
		Coupon  string
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	clock := stateNow
	defer func() { stateNow = clock }()
	stateNow = func() time.Time { return time.Unix(int64(ref.T0), 0) }
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("tours", "tours", "hash")
	if err != nil {
		t.Fatal(err)
	}
	for _, q := range []string{"UPDATE accounts SET money=20000000,gold=5000 WHERE userid=?",
		"INSERT INTO last_place(userid,place,at) VALUES(?,'level_001_lake',1) ON CONFLICT(userid) DO UPDATE SET place=excluded.place"} {
		if _, err = db.Exec(q, user); err != nil {
			t.Fatal(err)
		}
	}
	offers, err := s.tourOffers()
	if err != nil {
		t.Fatal(err)
	}
	str := func(v string) []byte { return append([]byte{0x14, byte(len(v))}, v...) }
	i64 := func(v int64) []byte { return le.AppendUint64([]byte{0x11}, uint64(v)) }
	in := func(fn func(tx *sql.Tx) (any, error)) any {
		tx, err := db.Begin()
		if err != nil {
			t.Fatal(err)
		}
		defer tx.Rollback()
		v, err := fn(tx)
		if err != nil {
			if err == errTourLimit {
				return "limit_exceeded"
			}
			return "error:" + err.Error()
		}
		if err = tx.Commit(); err != nil {
			t.Fatal(err)
		}
		return v
	}
	enter := func(place string, now float64) func(tx *sql.Tx) (any, error) {
		return func(tx *sql.Tx) (any, error) {
			from, err := placeIn(tx, user)
			if err != nil {
				return nil, err
			}
			access, _, err := s.enterPlace(tx, user, from, place, now)
			if err == nil {
				_, err = tx.Exec("UPDATE last_place SET place=? WHERE userid=?", place, user)
			}
			return access, err
		}
	}
	buy := func(gold bool, quote int64, now float64) func(tx *sql.Tx) (any, error) {
		return func(tx *sql.Tx) (any, error) {
			_, err := s.purchaseTour(tx, user, "level_012_north_sea", gold, quote, now)
			return err == nil, err
		}
	}
	north, copper := offers["level_012_north_sea"], offers["level_018_moskitnoe"]
	t0 := ref.T0
	coupon, _ := hex.DecodeString(ref.Coupon)
	steps := []func(tx *sql.Tx) (any, error){
		func(tx *sql.Tx) (any, error) {
			args := append(append(append([]byte{3, 0}, str("level_003_viiveri_lake")...), le.AppendUint32([]byte{0x0d}, 1)...), i64(690)...)
			_, err := s.purchaseTravel(tx, user, 37, append(args, 0))
			return err == nil, err
		},
		func(tx *sql.Tx) (any, error) {
			args := append(append(append([]byte{3, 0}, str("level_003_viiveri_lake_house")...), i64(2850000)...), 0x0f)
			_, err := s.purchaseTravel(tx, user, 33, append(args, 0))
			return err == nil, err
		},
		buy(false, north.Silver, t0),
		enter("level_012_north_sea", t0+10),
		func(tx *sql.Tx) (any, error) {
			if err := tickTours(tx, user, t0+10, true); err != nil {
				return nil, err
			}
			return true, tickTours(tx, user, t0+610, false)
		},
		enter("level_001_lake", t0+620),
		enter("level_012_north_sea", t0+630),
		func(tx *sql.Tx) (any, error) {
			if _, err := tx.Exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,?)", user, coupon, copper.TicketID, int64(t0)); err != nil {
				return nil, err
			}
			ok, _, err := s.redeemTour(tx, user, coupon, "level_018_moskitnoe", copper, t0+640)
			return ok, err
		},
		buy(true, north.Gold, t0+650),
		buy(false, north.Silver, t0+660),
		buy(false, north.Silver, t0+670),
	}
	check := func(n int, got any) {
		t.Helper()
		var want, have any
		w, _ := json.Marshal(ref.States[n])
		_ = json.Unmarshal(w, &want)
		h, _ := json.Marshal(got)
		_ = json.Unmarshal(h, &have)
		if !reflect.DeepEqual(want, have) {
			t.Fatalf("step %d %v state\n go %s\n py %s", n, ref.Steps[n][0], h, w)
		}
	}
	for n, step := range steps {
		if got := in(step); fmt.Sprint(got) != fmt.Sprint(ref.Steps[n][1]) {
			t.Fatalf("step %d %v: go %v, py %v", n, ref.Steps[n][0], got, ref.Steps[n][1])
		}
		check(n, tourSnapshot(t, db, user))
	}
	// The profile's house, access and tour arrays.
	var scene struct {
		Profiles map[string]struct {
			Raw                  string
			Houses, Owned, Tours [2]int
		}
	}
	sd, _ := os.ReadFile("scene_data.json")
	_ = json.Unmarshal(sd, &scene)
	form := scene.Profiles["3"]
	profileRaw, _ := base64.StdEncoding.DecodeString(form.Raw)
	got := in(func(tx *sql.Tx) (any, error) {
		b, err := s.profileOwnership(tx, user, profileRaw, form.Houses, form.Owned, form.Tours)
		return hex.EncodeToString(b), err
	})
	if got != ref.Profile {
		t.Fatalf("profile\n go %v\n py %s", got, ref.Profile)
	}
	last := len(ref.Steps) - 1
	in(func(tx *sql.Tx) (any, error) {
		if err := tickTours(tx, user, t0+math.Pow(10, 6), false); err != nil {
			return nil, err
		}
		_, err := expireTours(tx, user, t0+math.Pow(10, 6), "")
		return true, err
	})
	check(last, tourSnapshot(t, db, user))
}

// tourSnapshot is export_tours.snapshot: rental GUIDs show as their slots.
func tourSnapshot(t *testing.T, db *sql.DB, user int64) map[string]any {
	t.Helper()
	query := func(q string, scan func(*sql.Rows) []any) [][]any {
		rows, err := db.Query(q, user)
		if err != nil {
			t.Fatal(err)
		}
		defer rows.Close()
		var out [][]any
		for rows.Next() {
			out = append(out, scan(rows))
		}
		return out
	}
	slots := map[string]string{}
	query("SELECT asset_guid,slot FROM fishing_tour_assets WHERE userid=?", func(r *sql.Rows) []any {
		var g []byte
		var slot string
		_ = r.Scan(&g, &slot)
		slots[hex.EncodeToString(g)] = slot
		return nil
	})
	name := func(g string) any {
		if s, ok := slots[g]; ok {
			return s
		}
		return g
	}
	tours := query(`SELECT place,duration_game_minutes,purchase_count,started_at IS NOT NULL,used_seconds,source,currency,price
        FROM fishing_tours WHERE userid=? ORDER BY place`, func(r *sql.Rows) []any {
		var place, source, currency string
		var duration, count, price int64
		var started bool
		var used float64
		_ = r.Scan(&place, &duration, &count, &started, &used, &source, &currency, &price)
		return []any{place, duration, count, started, math.Round(used*1000) / 1000, source, currency, price}
	})
	sorted := func(rows [][]any) [][]any {
		sort.Slice(rows, func(i, j int) bool { return fmt.Sprint(rows[i]) < fmt.Sprint(rows[j]) })
		return rows
	}
	assets := sorted(query(`SELECT place,slot,item_id,count,revoked_at IS NOT NULL,replaceable FROM fishing_tour_assets WHERE userid=?`, func(r *sql.Rows) []any {
		var place, slot, item string
		var count, replaceable int64
		var revoked bool
		_ = r.Scan(&place, &slot, &item, &count, &revoked, &replaceable)
		return []any{place, slot, item, count, revoked, replaceable}
	}))
	live := sorted(query(`SELECT i.guid,i.item_id,i.count FROM inventory i JOIN fishing_tour_assets a ON a.userid=i.userid AND a.asset_guid=i.guid WHERE i.userid=?`, func(r *sql.Rows) []any {
		var g []byte
		var item string
		var count int64
		_ = r.Scan(&g, &item, &count)
		return []any{name(hex.EncodeToString(g)), item, count}
	}))
	rigs := query("SELECT rod_guid,rig_type,rig_name,comps,extra FROM rod_rigs WHERE userid=?", func(r *sql.Rows) []any {
		var rod []byte
		var kind int64
		var rigName sql.NullString
		var comps, extra string
		_ = r.Scan(&rod, &kind, &rigName, &comps, &extra)
		var cs [][]any
		var ex map[string]any
		_ = json.Unmarshal([]byte(comps), &cs)
		_ = json.Unmarshal([]byte(extra), &ex)
		out := [][]any{}
		for _, c := range cs {
			out = append(out, []any{c[0], name(fmt.Sprint(c[1])), c[2]})
		}
		for k, v := range ex {
			if s, ok := v.(string); ok {
				ex[k] = name(s)
			}
		}
		return []any{name(hex.EncodeToString(rod)), kind, rigName.String, out, ex}
	})
	sort.Slice(rigs, func(i, j int) bool { return fmt.Sprint(rigs[i]) < fmt.Sprint(rigs[j]) })
	var money, gold int64
	_ = db.QueryRow("SELECT money,gold FROM accounts WHERE userid=?", user).Scan(&money, &gold)
	owned := sorted(query("SELECT place,kind FROM travel_ownership WHERE userid=?", func(r *sql.Rows) []any {
		var place, kind string
		_ = r.Scan(&place, &kind)
		return []any{place, kind}
	}))
	nonNil := func(v [][]any) [][]any {
		if v == nil {
			return [][]any{}
		}
		return v
	}
	return map[string]any{"tours": nonNil(tours), "assets": nonNil(assets), "live": nonNil(live), "rigs": nonNil(rigs),
		"wallet": []int64{money, gold}, "owned": nonNil(owned)}
}
