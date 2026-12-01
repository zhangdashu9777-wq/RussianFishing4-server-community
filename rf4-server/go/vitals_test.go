package main

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"testing"
	"time"
)

func TestVitalsMatchBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/vitals.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		T0      float64
		Stock   [][]any
		Steps   [][3]any
		Replies []struct {
			Reply     *string
			Operation int
			Error     string
			Pushes    [][3]any
		}
		State     map[string]any
		Drinks    [][]any
		Counters  [][]any
		Inventory [][]any
		Meals     [][]any
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("vitals", "vitals", "hash")
	if err != nil {
		t.Fatal(err)
	}
	exec := func(q string, args ...any) {
		t.Helper()
		if _, err := db.Exec(q, args...); err != nil {
			t.Fatal(q, err)
		}
	}
	exec("INSERT INTO last_place(userid,place,at) VALUES(?,'level_001_lake',1) ON CONFLICT(userid) DO UPDATE SET place=excluded.place", user)
	for n, st := range ref.Stock {
		exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,?)", user, bytes.Repeat([]byte{byte(0x30 + n)}, 16), st[0], int(st[1].(float64)), n+1)
	}
	at := func(sec float64) time.Time {
		whole := math.Floor(ref.T0 + sec)
		return time.Unix(int64(whole), int64(math.Round((ref.T0+sec-whole)*1e9)))
	}
	for n, st := range ref.Steps {
		now := at(st[0].(float64))
		args, _ := hex.DecodeString(st[2].(string))
		var reply []byte
		var pushes []serverPush
		switch st[1] {
		case "3/9":
			pushes, err = s.activityReport(user, args, now)
		case "4/8":
			reply, pushes, err = s.useItem(user, args, now)
		case "3/13":
			reply, pushes, err = s.hotMeal(user, args, now)
		}
		want := ref.Replies[n]
		var op opError
		switch {
		case want.Operation != 0:
			if !errors.As(err, &op) || op.code != want.Operation {
				t.Fatalf("step %d: %v, baseline operation %d", n, err, want.Operation)
			}
		case want.Error != "":
			if err == nil || err.Error() != want.Error {
				t.Fatalf("step %d: %v, baseline %s", n, err, want.Error)
			}
		case err != nil:
			t.Fatalf("step %d: %v", n, err)
		case want.Reply == nil:
			if reply != nil {
				t.Fatalf("step %d replied % x", n, reply)
			}
		default:
			// Element timestamps (modified ticks, creation time) differ outside
			// this feature; mask the 16 bytes after the two condition floats.
			mask := func(h string) string {
				b, _ := hex.DecodeString(h)
				if i := bytes.Index(b, []byte{0, 0, 0x80, 0x3f, 0, 0, 0x80, 0x3f}); i >= 0 && i+24 <= len(b) {
					clear(b[i+8 : i+24])
				}
				return hex.EncodeToString(b)
			}
			if got := mask(hex.EncodeToString(reply)); got != mask(*want.Reply) {
				t.Fatalf("step %d %s\n go %s\n py %s", n, st[1], got, *want.Reply)
			}
		}
		var got []string
		for _, p := range pushes {
			if p.main == 2 && p.sub == 2 {
				got = append(got, hex.EncodeToString(p.payload))
			}
		}
		var py []string
		for _, p := range want.Pushes {
			py = append(py, p[2].(string))
		}
		if fmt.Sprint(got) != fmt.Sprint(py) {
			t.Fatalf("step %d 2/2\n go %v\n py %v", n, got, py)
		}
	}
	var row []any
	rows, _ := db.Query("SELECT * FROM player_vitals WHERE userid=?", user)
	cols, _ := rows.Columns()
	for rows.Next() {
		row = make([]any, len(cols))
		ptrs := make([]any, len(cols))
		for i := range row {
			ptrs[i] = &row[i]
		}
		_ = rows.Scan(ptrs...)
	}
	rows.Close()
	for i, c := range cols {
		if c != "userid" && !sameValue(ref.State[c], pyValue(row[i])) {
			t.Fatalf("player_vitals.%s = %v, baseline %v", c, row[i], ref.State[c])
		}
	}
	list := func(q string) string {
		rows, err := db.Query(q, user)
		if err != nil {
			t.Fatal(err)
		}
		defer rows.Close()
		cols, _ := rows.Columns()
		var out [][]any
		for rows.Next() {
			vals := make([]any, len(cols))
			ptrs := make([]any, len(cols))
			for i := range vals {
				ptrs[i] = &vals[i]
			}
			_ = rows.Scan(ptrs...)
			for i := range vals {
				vals[i] = pyValue(vals[i])
				if f, ok := vals[i].(int64); ok {
					vals[i] = float64(f)
				}
			}
			out = append(out, vals)
		}
		return fmt.Sprint(out)
	}
	for q, want := range map[string][][]any{
		"SELECT item_id,portions,remaining_seconds FROM player_drink_xp WHERE userid=? ORDER BY 1":                                                         ref.Drinks,
		"SELECT kind,item_id,count FROM item_counters WHERE userid=? ORDER BY 1,2":                                                                         ref.Counters,
		"SELECT lower(hex(guid)),count FROM inventory WHERE userid=? AND item_id IN ('apples','AV_shamp_1l','AV_shamp_p_a0','baked_potato') ORDER BY guid": ref.Inventory,
		"SELECT kitchen_id,game_day,at FROM kitchen_meals WHERE userid=?":                                                                                  ref.Meals,
	} {
		if got := list(q); got != fmt.Sprint(want) {
			t.Fatalf("%s\n go %s\n py %v", q, got, want)
		}
	}
}
