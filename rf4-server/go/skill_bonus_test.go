package main

import (
	"encoding/json"
	"fmt"
	"os"
	"testing"
)

func TestFishingBonusMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/skill_bonus_cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Progress  map[string]float64
		Points    [][3]int
		Rod, Reel string
		Rig       int
		Bonus     *struct {
			Size       float64 `json:"size_mult"`
			Catch      float64 `json:"catch_mult"`
			Star       float64 `json:"star_bonus"`
			RareWeight float64 `json:"rare_weight_mult"`
			Strength   float64 `json:"strength_mult"`
			Cast       float64 `json:"cast_mult"`
			Categories []int
		}
	}
	if err = json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("skillbonus", "skillbonus", "hash")
	if err != nil {
		t.Fatal(err)
	}
	for n, c := range cases {
		// Each case's skills live only in its own rolled-back transaction.
		tx, err := db.Begin()
		if err != nil {
			t.Fatal(err)
		}
		for _, q := range []string{"DELETE FROM skill_points WHERE userid=?", "DELETE FROM skill_state WHERE userid=?"} {
			if _, err = tx.Exec(q, user); err != nil {
				t.Fatal(err)
			}
		}
		for cat, v := range c.Progress {
			if _, err = tx.Exec("INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?)", user, cat, v); err != nil {
				t.Fatal(err)
			}
		}
		for _, p := range c.Points {
			if _, err = tx.Exec("INSERT INTO skill_points(userid,category,skill,points) VALUES(?,?,?,?)", user, p[0], p[1], p[2]); err != nil {
				t.Fatal(err)
			}
		}
		b, err := s.fishingBonus(tx, user, c.Rod, c.Reel, c.Rig)
		_ = tx.Rollback()
		if err != nil {
			t.Fatal(err)
		}
		got, want := "none", "none"
		if b != nil {
			got = fmt.Sprint(b.size, b.catch, b.star, b.rareWeight, b.strength, b.cast, b.categories)
		}
		if w := c.Bonus; w != nil {
			want = fmt.Sprint(w.Size, w.Catch, w.Star, w.RareWeight, w.Strength, w.Cast, w.Categories)
		}
		if got != want {
			t.Fatalf("case %d rod %q reel %q rig %d\n go %s\n py %s", n, c.Rod, c.Reel, c.Rig, got, want)
		}
	}
}
