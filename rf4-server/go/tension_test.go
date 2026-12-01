package main

import (
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"testing"
	"time"
)

func TestTensionMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/tension.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Rod   string
		Stock []string
		Cases []struct {
			Name     string
			Comps    [][]any
			Settings map[string]int
			Steps    []struct {
				Op     string
				T      float64
				Piece  string
				Report []any
				Clicks int
			}
			Inventory [][]any
			Wear      [][]any
			Rig       [][]any
			Line      *string
			Activity  map[string]int64
		}
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	g := func(s string) []byte { b, _ := hex.DecodeString(s); return b }
	loss, roll := lineLossFactor, snagRoll
	defer func() { lineLossFactor, snagRoll = loss, roll }()
	lineLossFactor = func() float64 { return 1 }
	snagRoll = func(*weekRandom) int { return 2 }
	items := []string{"feeder_10048_FD390", "bclp_5004", "mono_15065", "br_leader_40077", "c_hook_20712", "bloodworm", "crank_2603"}
	counts := []int{1, 1, 100, 25, 1, 5, 1}
	for _, c := range ref.Cases {
		t.Run(c.Name, func(t *testing.T) {
			s := testService(t)
			db := s.accounts.db
			user, err := s.accounts.register("t"+c.Name, c.Name, "hash")
			if err != nil {
				t.Fatal(err)
			}
			guids := append([]string{ref.Rod}, ref.Stock...)
			for n, guid := range guids {
				if _, err = db.Exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,?)", user, g(guid), items[n], counts[n], n+1); err != nil {
					t.Fatal(err)
				}
			}
			comps, _ := json.Marshal(c.Comps)
			extra, _ := json.Marshal(map[string]any{"line": ref.Stock[1], "reel": ref.Stock[0], "settings": c.Settings})
			if _, err = db.Exec("INSERT INTO rod_rigs(userid,rod_guid,rig_type,comps,extra,at) VALUES(?,?,10,?,?,1)", user, g(ref.Rod), string(comps), string(extra)); err != nil {
				t.Fatal(err)
			}
			f := newFishing(s, nil, user)
			f.push = func(byte, byte, []byte) error { return nil }
			clock := time.Unix(1795000000, 0)
			f.now = func() time.Time { return clock }
			rod := g(ref.Rod)
			f.rods[string(rod)] = &rodBite{inWater: true, dist: 30, kind: 10}
			for _, st := range c.Steps {
				clock = time.Unix(1795000000, 0).Add(time.Duration(st.T * float64(time.Second)))
				switch st.Op {
				case "tension":
					obj := append(object(23), 0)
					for _, v := range []float64{st.Report[0].(float64), st.Report[1].(float64), st.Report[2].(float64)} {
						obj = le.AppendUint32(obj, math.Float32bits(float32(v)))
					}
					obj = le.AppendUint32(le.AppendUint32(obj, 0), math.Float32bits(50))
					fight := byte(0)
					if st.Report[3].(bool) {
						fight = 1
					}
					obj = le.AppendUint32(le.AppendUint32(append(obj, fight), 0), 0)
					args := append([]byte{3, 0, 0x0c}, rod...)
					if st.Piece != "" {
						args = append(append(args, 0x0c), g(st.Piece)...)
					} else {
						args = append(args, 0)
					}
					f.tension(append(append(args, obj...), 0))
				case "lift":
					f.lift(append(append([]byte{1, 0, 0x0c}, rod...), 0))
				case "land":
					if _, err := f.breakPiece(rod, float64(max(0, st.Clicks-1)), false, nil, tensionReport{}); err != nil {
						t.Fatal(err)
					}
				}
			}
			var got, want []string
			rows, _ := db.Query("SELECT lower(hex(guid)),count FROM inventory WHERE userid=? ORDER BY guid", user)
			for rows.Next() {
				var guid string
				var n int64
				_ = rows.Scan(&guid, &n)
				for _, known := range guids {
					if guid == known {
						got = append(got, fmt.Sprintf("%s %d", guid, n))
					}
				}
			}
			rows.Close()
			for _, r := range c.Inventory {
				want = append(want, fmt.Sprintf("%s %d", r[0], int64(r[1].(float64))))
			}
			if fmt.Sprint(got) != fmt.Sprint(want) {
				t.Fatalf("inventory\n go %v\n py %v", got, want)
			}
			got, want = nil, nil
			rows, _ = db.Query(`SELECT lower(hex(owner_guid)),part,used,broken FROM item_wear WHERE userid=? AND (broken=1 OR part IN ('reel.brake','line'))
                ORDER BY owner_guid,part`, user)
			for rows.Next() {
				var owner, part string
				var used float64
				var broken int
				_ = rows.Scan(&owner, &part, &used, &broken)
				got = append(got, fmt.Sprintf("%s %s %.9g %d", owner, part, used, broken))
			}
			rows.Close()
			for _, r := range c.Wear {
				want = append(want, fmt.Sprintf("%s %s %.9g %d", r[0], r[1], r[2].(float64), int(r[3].(float64))))
			}
			if fmt.Sprint(got) != fmt.Sprint(want) {
				t.Fatalf("wear\n go %v\n py %v", got, want)
			}
			var rawComps, rawExtra string
			_ = db.QueryRow("SELECT comps,extra FROM rod_rigs WHERE userid=? AND rod_guid=?", user, rod).Scan(&rawComps, &rawExtra)
			var gotComps []any
			_ = json.Unmarshal([]byte(rawComps), &gotComps)
			if fmt.Sprint(gotComps) != fmt.Sprint(toAny(c.Rig)) {
				t.Fatalf("rig %v, baseline %v", gotComps, c.Rig)
			}
			var ex struct{ Line *string }
			_ = json.Unmarshal([]byte(rawExtra), &ex)
			if (ex.Line == nil) != (c.Line == nil) || ex.Line != nil && *ex.Line != *c.Line {
				t.Fatalf("line %v, baseline %v", ex.Line, c.Line)
			}
			for k, v := range c.Activity {
				var n int64
				_ = db.QueryRow("SELECT "+k+" FROM player_activity WHERE userid=?", user).Scan(&n)
				if n != v {
					t.Fatalf("%s %d, baseline %d", k, n, v)
				}
			}
		})
	}
}

func toAny(v [][]any) []any {
	out := make([]any, len(v))
	for i := range v {
		out[i] = v[i]
	}
	return out
}
