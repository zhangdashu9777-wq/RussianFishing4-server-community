package main

import (
	"bytes"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"strings"
	"testing"
	"time"
)

type landCase struct {
	Name, Place, Fish, Species, Payload string
	RodID                               string `json:"rod_id"`
	Seed                                uint64
	Exp, Level, Weight                  int64
	Premium                             bool
	Prior                               [][]any
	Rows                                map[string]map[string]any
	Account                             map[string]int64
	Skill, Skills                       map[string]float64
	SkillReceipt                        string `json:"skill_receipt"`
	Cards                               map[string]map[string]any
	Happy                               bool
	Drinks                              [][]any
	History                             [][]any
	AwardItems                          []string `json:"award_items"`
	ProfileSpan                         [2]int   `json:"profile_span"`
	Quals                               map[string][][]any
	UID                                 int64 `json:"uid"`
	Notice                              string
	Pushes                              []string
	Qual                                [][2]int
	CardRoll                            float64 `json:"card_roll"`
	CardGUID                            string  `json:"card_guid"`
}

// cardSegment is the won card's DTO11301 with both modification ticks masked.
func cardSegment(t *testing.T, b []byte) []byte {
	t.Helper()
	at := bytes.LastIndex(b, object(11301))
	if at < 0 {
		return nil
	}
	end := bytes.LastIndex(b, []byte{3, 2, '6', '1'})
	card := bytes.Clone(b[at:end])
	n := len(card)
	clear(card[n-28 : n-20])
	clear(card[n-58-28 : n-58-20])
	return card
}

func compareRow(t *testing.T, db *sql.DB, table, key string, value []byte, user int64, want map[string]any) {
	t.Helper()
	rows, err := db.Query("SELECT * FROM "+table+" WHERE userid=? AND "+key+"=?", user, value)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	cols, _ := rows.Columns()
	if !rows.Next() {
		if want != nil {
			t.Fatalf("%s: no row", table)
		}
		return
	}
	if want == nil {
		t.Fatalf("%s: unexpected row", table)
	}
	vals := make([]any, len(cols))
	ptrs := make([]any, len(cols))
	for i := range vals {
		ptrs[i] = &vals[i]
	}
	if err = rows.Scan(ptrs...); err != nil {
		t.Fatal(err)
	}
	for i, col := range cols {
		if col != "userid" && !sameValue(want[col], pyValue(vals[i])) {
			t.Fatalf("%s.%s = %#v, baseline %#v", table, col, pyValue(vals[i]), want[col])
		}
	}
}

// pyValue renders a SQLite value like the export's Python formatting.
func pyValue(v any) any {
	switch x := v.(type) {
	case nil:
		return nil
	case []byte:
		return hex.EncodeToString(x)
	case float64:
		return x
	case int64:
		return x
	case string:
		return x
	}
	return fmt.Sprint(v)
}

func sameValue(want, got any) bool {
	switch w := want.(type) {
	case nil:
		return got == nil
	case float64:
		switch g := got.(type) {
		case int64:
			return w == float64(g)
		case float64:
			return w == g
		}
	case string:
		g, ok := got.(string)
		return ok && w == g
	}
	return false
}

// segments splits a 14/4 result at its profile (DTO307) and masks the
// fish's modification ticks, which are a server-wide counter.
func landSegments(t *testing.T, b []byte) (head, profile []byte) {
	t.Helper()
	at := bytes.Index(b, object(307))
	if at < 0 {
		t.Fatal("no profile in 14/4 result")
	}
	head = bytes.Clone(b[:at])
	fish := bytes.Index(head, object(25))
	n := int(head[fish+5])
	clear(head[fish+6+n+10+86 : fish+6+n+10+94])
	return head, b[at:]
}

func TestLandingMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/land.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Rod, Hook, Line, Bait string
		Now                   float64
		Cases                 []landCase
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	now := time.Unix(int64(ref.Now), int64((ref.Now-float64(int64(ref.Now)))*1e9))
	g := func(s string) []byte { b, _ := hex.DecodeString(s); return b }
	if len(ref.Cases) < 9 {
		t.Fatalf("only %d cases", len(ref.Cases))
	}
	random, guid := cardRandom, cardGUID
	t.Cleanup(func() { cardRandom, cardGUID = random, guid })
	for _, c := range ref.Cases {
		t.Run(c.Name, func(t *testing.T) {
			s := testService(t)
			db := s.accounts.db
			user, err := s.accounts.register("land"+c.Name, c.Name, "hash")
			if err != nil {
				t.Fatal(err)
			}
			exec := func(q string, args ...any) {
				t.Helper()
				if _, err := db.Exec(q, args...); err != nil {
					t.Fatal(q, err)
				}
			}
			// The baseline's new accounts hold 50.00 silver and no gold.
			exec("UPDATE accounts SET exp=?,level=?,money=5000,gold=0 WHERE userid=?", c.Exp, c.Level, user)
			// The baseline creates accounts with 0% skill progress (2026-11-17 rule).
			exec("UPDATE skill_state SET progress=0 WHERE userid=?", user)
			for category, progress := range c.Skill {
				exec("UPDATE skill_state SET progress=? WHERE userid=? AND category=?", progress, user, category)
			}
			exec("INSERT INTO last_place(userid,place,at) VALUES(?,?,1) ON CONFLICT(userid) DO UPDATE SET place=excluded.place", user, c.Place)
			if c.Premium {
				exec("INSERT INTO xp_entitlements(userid,premium_until) VALUES(?,?)", user, int64(ref.Now)+3600)
			}
			if c.Happy {
				if err := s.activateHappyHour(user, time.Unix(int64(ref.Now)-100, 0)); err != nil {
					t.Fatal(err)
				}
				// The baseline's session opened 100 seconds before the catch.
				exec("INSERT INTO player_activity(userid,online_seconds) VALUES(?,100)", user)
			}
			for i, row := range []struct{ guid, id string }{{ref.Rod, c.RodID}, {ref.Hook, "orig_20008_14"}, {ref.Line, "mono_15065"}, {ref.Bait, "bloodworm"}} {
				exec("INSERT INTO inventory(userid,guid,item_id,bought_at) VALUES(?,?,?,?)", user, g(row.guid), row.id, i+1)
			}
			exec("INSERT INTO rod_rigs(userid,rod_guid,rig_type,comps,extra,at) VALUES(?,?,1,?,?,1)", user, g(ref.Rod),
				`[[12,"`+ref.Hook+`",1],[27,"`+ref.Bait+`",300]]`, `{"line":"`+ref.Line+`","reel":null}`)
			tables, _ := s.catalog.bites.load()
			economy, _ := s.catalog.market.load()
			fish, err := tables.pickFish(economy, db, user, c.Place, newWeekRandom(c.Seed), nil, baitContext{}, nil)
			if err != nil || fish == nil || fish.Species != c.Species || fish.WeightG != c.Weight {
				t.Fatalf("drew %+v, baseline %s %dg (%v)", fish, c.Species, c.Weight, err)
			}
			fish.GUID = g(c.Fish)
			for i, p := range c.Prior {
				species := p[0].(string)
				if species == "SPECIES" {
					species = fish.Species
				}
				owner := user
				if p[2] == "other" {
					owner = user + 1000
				}
				exec("INSERT INTO catch_xp_awards VALUES(?,?,?,?,1,1,1,'{}',?,?)", owner, bytes.Repeat([]byte{byte(i + 1)}, 16),
					species, int64(p[1].(float64)), p[3], int64(p[4].(float64)))
			}
			for i, h := range c.History {
				exec(`INSERT INTO catch_history(userid,guid,species,weight_g,length_m,grade,rarity,bait,place,caught_at,xp,source)
					VALUES(?,?,?,1000,0.3,?,0,NULL,?,?,10,'live')`, user, bytes.Repeat([]byte{byte(0xc0 + i)}, 16), h[0], int(h[1].(float64)), c.Place, h[2])
			}
			for _, d := range c.Drinks {
				exec("INSERT INTO player_drink_xp VALUES(?,?,?,?)", user, d[0], int(d[1].(float64)), d[2])
			}
			for i, sid := range c.AwardItems {
				exec("INSERT INTO inventory(userid,guid,item_id,bought_at) VALUES(?,?,?,?)", user, bytes.Repeat([]byte{byte(0xd0 + i)}, 16), sid, 100+i)
			}
			for _, q := range c.Qual {
				for i := range q[1] {
					exec("INSERT INTO qualification_jig_catches VALUES(?,?,?,?,1)", user, q[0], fmt.Sprintf("zz%d", i), bytes.Repeat([]byte{0xee}, 16))
				}
			}
			cardRandom = func() float64 { return c.CardRoll }
			cardGUID = func() []byte { return g(c.CardGUID) }
			got, awarded, err := s.settleCatch(user, g(ref.Rod), castFacts{rigKind: 1, dist: math.NaN()}, fish, now)
			if err != nil || !awarded {
				t.Fatalf("settle: %v awarded=%v", err, awarded)
			}
			compareRow(t, db, "catch_card_rolls", "fish_guid", fish.GUID, user, c.Cards["catch_card_rolls"])
			compareRow(t, db, "player_fish_cards", "fish_guid", fish.GUID, user, c.Cards["player_fish_cards"])
			compareRow(t, db, "player_card_states", "guid", g(c.CardGUID), user, c.Cards["player_card_states"])
			for table, query := range map[string]string{
				"qualification_jig_catches": "SELECT * FROM qualification_jig_catches WHERE userid=? ORDER BY 2,3",
				"qualification_badges":      "SELECT * FROM qualification_badges WHERE userid=? ORDER BY 2,3",
				"profile_awards":            "SELECT * FROM profile_awards WHERE userid=? ORDER BY award_key",
			} {
				rows, err := db.Query(query, user)
				if err != nil {
					t.Fatal(err)
				}
				cols, _ := rows.Columns()
				var gotRows [][]any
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
					vals[0] = nil // userid
					gotRows = append(gotRows, vals)
				}
				rows.Close()
				want := c.Quals[table]
				if len(want) != len(gotRows) {
					t.Fatalf("%s: %v, baseline %v", table, gotRows, want)
				}
				for i := range want {
					for j := 1; j < len(want[i]); j++ {
						if table == "profile_awards" && j == 2 && want[i][5] != "inventory" {
							// The award GUID is uuid5 of the owner and award key.
							key, _ := want[i][1].(string)
							pyOwner := int64(want[i][0].(float64))
							if want[i][2] != hex.EncodeToString(uuid5URL(fmt.Sprintf("rf4:profile-award:%d:%s", pyOwner, key))) ||
								gotRows[i][2] != hex.EncodeToString(uuid5URL(fmt.Sprintf("rf4:profile-award:%d:%s", user, key))) {
								t.Fatalf("award GUID %v, baseline %v", gotRows[i][2], want[i][2])
							}
							continue
						}
						if !sameValue(want[i][j], gotRows[i][j]) {
							t.Fatalf("%s row %d: %v, baseline %v", table, i, gotRows[i], want[i])
						}
					}
				}
			}
			var notice, username string
			_ = db.QueryRow("SELECT name FROM accounts WHERE userid=?", user).Scan(&username)
			_ = db.QueryRow("SELECT events_json FROM catch_record_notifications WHERE userid=? AND guid=?", user, fish.GUID).Scan(&notice)
			want := strings.NewReplacer(fmt.Sprintf(`"userid":%d,"username":"%s"`, c.UID, c.Name),
				fmt.Sprintf(`"userid":%d,"username":"%s"`, user, username)).Replace(c.Notice)
			if notice != want {
				t.Fatalf("record notices\n go %s\n py %s", notice, want)
			}
			var events []recordEvent
			_ = json.Unmarshal([]byte(c.Notice), &events)
			var pushes []string
			for _, e := range events {
				if e.Kind != "personal" {
					b, err := recordNotice(e)
					if err != nil {
						t.Fatal(err)
					}
					pushes = append(pushes, hex.EncodeToString(b))
				}
			}
			if fmt.Sprint(pushes) != fmt.Sprint(c.Pushes) {
				t.Fatalf("notice pushes\n go %v\n py %v", pushes, c.Pushes)
			}
			if py, gc := cardSegment(t, g(c.Payload)), cardSegment(t, got); !bytes.Equal(py, gc) {
				t.Fatalf("card object\n go % x\n py % x", gc, py)
			}
			for table, want := range c.Rows {
				q := "SELECT * FROM " + table + " WHERE userid=? AND guid=?"
				rows, err := db.Query(q, user, fish.GUID)
				if err != nil {
					t.Fatal(err)
				}
				cols, _ := rows.Columns()
				if !rows.Next() {
					t.Fatalf("%s: no row", table)
				}
				vals := make([]any, len(cols))
				ptrs := make([]any, len(cols))
				for i := range vals {
					ptrs[i] = &vals[i]
				}
				if err = rows.Scan(ptrs...); err != nil {
					t.Fatal(err)
				}
				rows.Close()
				for i, col := range cols {
					if col == "userid" {
						continue
					}
					if !sameValue(want[col], pyValue(vals[i])) {
						t.Fatalf("%s.%s = %#v, baseline %#v", table, col, pyValue(vals[i]), want[col])
					}
				}
			}
			skills := map[string]float64{}
			rows, err := db.Query("SELECT category,progress FROM skill_state WHERE userid=?", user)
			if err != nil {
				t.Fatal(err)
			}
			for rows.Next() {
				var category string
				var progress float64
				_ = rows.Scan(&category, &progress)
				skills[category] = progress
			}
			rows.Close()
			if fmt.Sprint(skills) != fmt.Sprint(c.Skills) {
				t.Fatalf("skills %v, baseline %v", skills, c.Skills)
			}
			var receipt string
			_ = db.QueryRow("SELECT changes_json FROM catch_skill_awards WHERE userid=? AND guid=?", user, fish.GUID).Scan(&receipt)
			if receipt != c.SkillReceipt {
				t.Fatalf("skill receipt %s, baseline %s", receipt, c.SkillReceipt)
			}
			var exp, level int64
			_ = db.QueryRow("SELECT exp,level FROM accounts WHERE userid=?", user).Scan(&exp, &level)
			if exp != c.Account["exp"] || level != c.Account["level"] {
				t.Fatalf("account %d/%d, baseline %v", exp, level, c.Account)
			}
			pyHead, pyProfile := landSegments(t, g(c.Payload))
			goHead, goProfile := landSegments(t, got)
			if !bytes.Equal(goHead, pyHead) {
				at := 0
				for at < min(len(goHead), len(pyHead)) && goHead[at] == pyHead[at] {
					at++
				}
				t.Fatalf("14/4 result differs at byte %d (go %d, baseline %d bytes)\n go % x\n py % x", at, len(goHead), len(pyHead),
					goHead[max(0, at-8):min(len(goHead), at+24)], pyHead[max(0, at-8):min(len(pyHead), at+24)])
			}
			// The whole after-award profile, except that the baseline keeps the
			// captured sample's avatar URL (str16) where Go sends none.
			py := g(c.Payload)[c.ProfileSpan[0]:c.ProfileSpan[1]]
			avatar := 5 + 4 + 1 + int(py[9]) + 4 + 28 + 16
			py = append(append(bytes.Clone(py[:avatar]), 0xff, 0xff), py[avatar+2+int(le.Uint16(py[avatar:])):]...)
			le.PutUint32(py[5:], uint32(user))
			if len(goProfile) < len(py) || !bytes.Equal(goProfile[:len(py)], py) {
				at := 0
				for at < min(len(goProfile), len(py)) && goProfile[at] == py[at] {
					at++
				}
				// The second captured URL (pglnncllkih) is an empty str16 in one
				// baseline template; Go clears both URLs.
				if bytes.HasPrefix(py[at:], []byte{0, 0}) && bytes.HasPrefix(goProfile[at:], []byte{0xff, 0xff}) {
					py[at], py[at+1] = 0xff, 0xff
				}
				for at < min(len(goProfile), len(py)) && goProfile[at] == py[at] {
					at++
				}
			}
			if len(goProfile) < len(py) || !bytes.Equal(goProfile[:len(py)], py) {
				at := 0
				for at < min(len(goProfile), len(py)) && goProfile[at] == py[at] {
					at++
				}
				t.Fatalf("profile differs at byte %d\n go % x\n py % x", at, goProfile[at:min(len(goProfile), at+24)], py[at:min(len(py), at+24)])
			}
			_ = pyProfile
		})
	}
}

func TestLandFlowAndReplay(t *testing.T) {
	s := testService(t)
	user, rod, hook := rigAccount(t, s, 1)
	f := newFishing(s, nil, user)
	f.unbaited = true // timer mechanics, not the bait plan
	ch := capture(f)
	f.mu.Lock()
	f.rods[string(rod)] = &rodBite{inWater: true, castAt: time.Now().Add(-time.Minute), dist: 20, kind: 1}
	f.mu.Unlock()
	f.schedule(rod, rodGear{1, hook}, 0, scheduleOpts{})
	p := waitPush(t, ch, 2*time.Second)
	guid := bytes.Clone(p.payload[29:45])
	f.event(biteReport(rod, guid, 8))
	f.strike(append(append([]byte{4, 0, 0x0c}, rod...), append([]byte{0x0c}, guid...)...))
	f.mu.Lock()
	kg := float32(f.rods[string(rod)].accepted.PhysicalG) / 1000
	f.mu.Unlock()
	// Without a positive hooked weight in 14/8 the retrieve lands nothing.
	_ = kg
	retrieve := append([]byte{1, 0, 0x0c}, rod...)
	b, silent, err := f.call(4, retrieve, time.Now())
	if err != nil || silent || bytes.Contains(b, object(25)) {
		t.Fatalf("retrieve without a fight landed a fish: %v", err)
	}
	var n int
	_ = s.accounts.db.QueryRow("SELECT count(*) FROM catch_xp_awards WHERE userid=?", user).Scan(&n)
	if n != 0 {
		t.Fatal("empty retrieve awarded XP")
	}
	// Cast again; this time the hooked weight is the pushed fish.
	f.mu.Lock()
	f.rods[string(rod)] = &rodBite{gen: 100, inWater: true, castAt: time.Now().Add(-time.Minute), dist: 20, kind: 1}
	f.mu.Unlock()
	f.schedule(rod, rodGear{1, hook}, 0, scheduleOpts{})
	p = waitPush(t, ch, 2*time.Second)
	guid = bytes.Clone(p.payload[29:45])
	f.event(biteReport(rod, guid, 8))
	f.mu.Lock()
	fish := f.rods[string(rod)].accepted
	f.mu.Unlock()
	f.fight(fightReport(rod, float32(fish.PhysicalG)/1000))
	b, _, err = f.call(4, retrieve, time.Now())
	if err != nil || !bytes.Contains(b, guid) || !bytes.Contains(b, object(25)) {
		t.Fatalf("landing did not return the hooked fish: %v", err)
	}
	f.mu.Lock()
	if st := f.rods[string(rod)]; st.inWater || st.accepted != nil || st.fish != nil {
		t.Fatal("rod still holds the landed fish")
	}
	f.mu.Unlock()
	// The pending catch is what 14/5 keeps and 20/2 sells.
	_ = s.accounts.db.QueryRow("SELECT count(*) FROM catch_pending WHERE userid=? AND guid=?", user, guid).Scan(&n)
	if n != 1 {
		t.Fatal("landed fish is not pending")
	}
	// Replaying the same landing returns the first award without a second one.
	var exp int64
	_ = s.accounts.db.QueryRow("SELECT exp FROM accounts WHERE userid=?", user).Scan(&exp)
	again, awarded, err := s.settleCatch(user, rod, castFacts{rigKind: 1, dist: math.NaN()}, fish, time.Now())
	var after int64
	_ = s.accounts.db.QueryRow("SELECT exp FROM accounts WHERE userid=?", user).Scan(&after)
	if err != nil || awarded || after != exp || !bytes.Contains(again, guid) {
		t.Fatalf("replay awarded=%v exp %d->%d err=%v", awarded, exp, after, err)
	}
}
