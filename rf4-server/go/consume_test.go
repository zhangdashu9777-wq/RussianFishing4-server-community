package main

import (
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"testing"
)

func TestConsumeMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/consume.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Rod, Hook string
		Cases     []struct {
			Name          string
			Stock         [][]any
			Comps         [][]any
			Actions       []string
			Inventory     [][]any
			TemplateCount [][]any `json:"template_count"`
			Discarded     []string
			Rig           [][]any
			Pushes        [][]any
		}
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	g := func(s string) []byte { b, _ := hex.DecodeString(s); return b }
	consumed := func(id string) bool {
		return id == "bloodworm" || id == "maggot" || id == "bread" || id == "worm_01" || strings.HasPrefix(id, "pva_stick")
	}
	for _, c := range ref.Cases {
		t.Run(c.Name, func(t *testing.T) {
			s := testService(t)
			db := s.accounts.db
			user, err := s.accounts.register("eat"+c.Name, c.Name, "hash")
			if err != nil {
				t.Fatal(err)
			}
			exec := func(q string, args ...any) {
				t.Helper()
				if _, err := db.Exec(q, args...); err != nil {
					t.Fatal(q, err)
				}
			}
			exec("DELETE FROM inventory WHERE userid=?", user)
			exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,1)", user, g(ref.Rod), "tele_10012_tl16")
			exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,2)", user, g(ref.Hook), "orig_20008_14")
			for i, st := range c.Stock {
				exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,?)", user, g(st[0].(string)), st[1], int64(st[2].(float64)), 3+i)
			}
			comps := [][3]any{{12, ref.Hook, 250}}
			for _, cp := range c.Comps {
				comps = append(comps, [3]any{int(cp[0].(float64)), cp[1], int(cp[2].(float64))})
			}
			list, _ := json.Marshal(comps)
			exec(`INSERT INTO rod_rigs(userid,rod_guid,rig_type,comps,extra,at) VALUES(?,?,1,?,'{"line":null,"reel":null}',1)`, user, g(ref.Rod), string(list))
			// A logged-in player's backpack listing has already normalized starter bait.
			tx, err := db.Begin()
			if err != nil {
				t.Fatal(err)
			}
			if _, err = s.backpackItems(tx, user); err != nil {
				t.Fatal(err)
			}
			if err = tx.Commit(); err != nil {
				t.Fatal(err)
			}
			var removed []string
			for _, a := range c.Actions {
				class := 27
				if a == "_consume_pva" {
					class = 30
				}
				pushes, err := s.consumeRigStock(user, g(ref.Rod), class)
				if err != nil {
					t.Fatal(err)
				}
				for _, p := range pushes {
					if p.sub == 21 {
						for i := 10; i+16 <= len(p.payload); i += 16 {
							removed = append(removed, hex.EncodeToString(p.payload[i:i+16]))
						}
					}
				}
			}
			var got, want []string
			rows, err := db.Query("SELECT hex(guid),item_id,count FROM inventory WHERE userid=? ORDER BY item_id,guid", user)
			if err != nil {
				t.Fatal(err)
			}
			for rows.Next() {
				var guid, id string
				var n int64
				_ = rows.Scan(&guid, &id, &n)
				if consumed(id) {
					got = append(got, fmt.Sprintf("%s %s %d", fixedGUID(strings.ToLower(guid)), id, n))
				}
			}
			rows.Close()
			for _, r := range c.Inventory {
				if consumed(r[1].(string)) {
					want = append(want, fmt.Sprintf("%s %s %d", fixedGUID(r[0].(string)), r[1], int64(r[2].(float64))))
				}
			}
			sortStrings(want)
			sortStrings(got)
			if fmt.Sprint(got) != fmt.Sprint(want) {
				t.Fatalf("bait stock\n go %v\n py %v", got, want)
			}
			var counts, wantCounts []string
			rows, err = db.Query("SELECT lower(hex(guid)),count FROM template_count WHERE userid=? ORDER BY 1", user)
			if err != nil {
				t.Fatal(err)
			}
			for rows.Next() {
				var guid string
				var n int64
				_ = rows.Scan(&guid, &n)
				counts = append(counts, fmt.Sprintf("%s %d", guid, n))
			}
			rows.Close()
			for _, r := range c.TemplateCount {
				wantCounts = append(wantCounts, fmt.Sprintf("%s %d", r[0], int64(r[1].(float64))))
			}
			var dropped []string
			rows, err = db.Query("SELECT lower(hex(guid)) FROM discarded WHERE userid=? ORDER BY 1", user)
			if err != nil {
				t.Fatal(err)
			}
			for rows.Next() {
				var guid string
				_ = rows.Scan(&guid)
				dropped = append(dropped, guid)
			}
			rows.Close()
			if fmt.Sprint(counts) != fmt.Sprint(wantCounts) || fmt.Sprint(dropped) != fmt.Sprint(c.Discarded) {
				t.Fatalf("template stock %v %v, baseline %v %v", counts, dropped, wantCounts, c.Discarded)
			}
			var rig string
			_ = db.QueryRow("SELECT comps FROM rod_rigs WHERE userid=? AND rod_guid=?", user, g(ref.Rod)).Scan(&rig)
			wantRig, _ := json.Marshal(c.Rig)
			var gotRig, pyRig any
			_ = json.Unmarshal([]byte(rig), &gotRig)
			_ = json.Unmarshal(wantRig, &pyRig)
			var pyRemoved []string
			for _, p := range c.Pushes {
				if p[0] == "removed" {
					for _, x := range p[1].([]any) {
						pyRemoved = append(pyRemoved, x.(string))
					}
				}
			}
			if fmt.Sprint(removed) != fmt.Sprint(pyRemoved) {
				t.Fatalf("removed %v, baseline %v", removed, pyRemoved)
			}
			if fmt.Sprint(gotRig) != fmt.Sprint(pyRig) {
				t.Fatalf("rig %s, baseline %s", rig, wantRig)
			}
		})
	}
}

// fixedGUID hides the random GUID of a stack split off a mounted piece.
func fixedGUID(g string) string {
	if strings.HasPrefix(g, "a") && strings.Count(g, g[:2]) == 16 || strings.HasPrefix(g, "7fa5") || strings.HasPrefix(g, "a55e") || strings.HasPrefix(g, "c781") || strings.HasPrefix(g, "49ce") {
		return g
	}
	return "split"
}

func sortStrings(v []string) {
	for i := 1; i < len(v); i++ {
		for j := i; j > 0 && v[j] < v[j-1]; j-- {
			v[j], v[j-1] = v[j-1], v[j]
		}
	}
}
