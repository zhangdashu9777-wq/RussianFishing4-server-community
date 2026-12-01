package main

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"strconv"
	"strings"
	"testing"
)

func TestCardStorageMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/cards.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		UID     int64
		Items   []string
		Ticks   uint64
		Deck    string
		Now     int64
		Steps   [][2]string
		Replies []*string
		State   map[string][][]any
		Money   int64
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("cards", "cards", "hash")
	if err != nil {
		t.Fatal(err)
	}
	if err = cardTables.load("../data"); err != nil {
		t.Fatal(err)
	}
	var defs struct {
		Cards map[string]struct{ Species string }
	}
	defRaw, _ := os.ReadFile("../data/card_collection_defs.json")
	_ = json.Unmarshal(defRaw, &defs)
	for n, item := range ref.Items {
		guid, fish := bytes.Repeat([]byte{byte(0x40 + n)}, 16), bytes.Repeat([]byte{byte(0x80 + n)}, 16)
		var bait, place any
		if n%2 == 1 {
			bait = "bloodworm"
		}
		if n%3 != 0 {
			place = "level_001_lake"
		}
		if _, err = db.Exec(`INSERT INTO player_fish_cards(userid,fish_guid,guid,item_id,species,weight_g,length_m,grade,rarity,bait,place,
            caught_at,acquired_at,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'catch_drop')`, user, fish, guid, item, defs.Cards[item].Species,
			1000+n, 0.3+float64(n)/100, 2+n%3, n%2, bait, place, 1795000000.5+float64(n), 1795000000+n); err != nil {
			t.Fatal(err)
		}
		if _, err = db.Exec("INSERT INTO player_card_states(userid,guid,state,updated_at,reason) VALUES(?,?,'pending',?,'catch_drop')", user, guid, 1795000000+n); err != nil {
			t.Fatal(err)
		}
	}
	deck, _ := hex.DecodeString(ref.Deck)
	revision, guid, clock := fixedRevision, cardGUID, cardNow
	defer func() { fixedRevision, cardGUID, cardNow = revision, guid, clock }()
	fixedRevision = ref.Ticks
	cardGUID = func() []byte { return bytes.Clone(deck) }
	cardNow = func() int64 { return ref.Now }
	for n, st := range ref.Steps {
		parts := strings.Split(st[0], "/")
		main, _ := strconv.Atoi(parts[0])
		sub, _ := strconv.Atoi(parts[1])
		args, _ := hex.DecodeString(st[1])
		got, err := s.call(user, byte(main), byte(sub), append([]byte{3, 3, '5', '2', '4'}, args...))
		if err != nil {
			t.Fatalf("step %d %s: %v", n, st[0], err)
		}
		want, _ := hex.DecodeString(*ref.Replies[n])
		if !bytes.Equal(got, want) {
			at := 0
			for at < min(len(got), len(want)) && got[at] == want[at] {
				at++
			}
			t.Fatalf("step %d %s differs at %d (go %d, baseline %d bytes)\n go % x\n py % x", n, st[0], at, len(got), len(want),
				got[max(0, at-8):min(len(got), at+24)], want[max(0, at-8):min(len(want), at+24)])
		}
	}
	for table, want := range ref.State {
		q := "SELECT * FROM " + table + " WHERE userid=? ORDER BY 2,3"
		if table == "profile_awards" {
			q = "SELECT * FROM profile_awards WHERE userid=? AND source='card_deck' ORDER BY award_key"
		}
		rows, err := db.Query(q, user)
		if err != nil {
			t.Fatal(err)
		}
		cols, _ := rows.Columns()
		var got [][]any
		for rows.Next() {
			vals := make([]any, len(cols))
			ptrs := make([]any, len(cols))
			for i := range vals {
				ptrs[i] = &vals[i]
			}
			_ = rows.Scan(ptrs...)
			for i := range vals {
				vals[i] = pyValue(vals[i])
			}
			got = append(got, vals)
		}
		rows.Close()
		if len(got) != len(want) {
			t.Fatalf("%s: %d rows, baseline %d", table, len(got), len(want))
		}
		for i := range want {
			for j := 1; j < len(want[i]); j++ {
				if table == "profile_awards" && j == 2 {
					key := want[i][1].(string)
					if got[i][2] != hex.EncodeToString(uuid5URL(fmt.Sprintf("rf4:profile-award:%d:%s", user, key))) {
						t.Fatalf("award GUID %v", got[i][2])
					}
					continue
				}
				if !sameValue(want[i][j], got[i][j]) {
					t.Fatalf("%s row %d col %s: %v, baseline %v", table, i, cols[j], got[i][j], want[i][j])
				}
			}
		}
	}
	var money int64
	_ = db.QueryRow("SELECT money FROM accounts WHERE userid=?", user).Scan(&money)
	if money != ref.Money {
		t.Fatalf("money %d, baseline %d", money, ref.Money)
	}
}
