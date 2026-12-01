package main

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"os"
	"testing"
)

func TestWearViewMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/wear_view.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Cases []struct {
			Item, GUID, Element string
			Wear                [][]any
		}
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("wearview", "wearview", "hash")
	if err != nil {
		t.Fatal(err)
	}
	for n, c := range ref.Cases {
		guid, _ := hex.DecodeString(c.GUID)
		if _, err = db.Exec("INSERT INTO inventory(userid,guid,item_id,bought_at) VALUES(?,?,?,?)", user, guid, c.Item, 1795000000+n); err != nil {
			t.Fatal(err)
		}
		for _, w := range c.Wear {
			if _, err = db.Exec("INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,?,?,?,?,1)", user, guid, w[0], w[1], w[2]); err != nil {
				t.Fatal(err)
			}
		}
	}
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	items, err := s.backpackItems(tx, user)
	if err != nil {
		t.Fatal(err)
	}
	index := packIndex(items)
	assets, err := loadRigAssets()
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range ref.Cases {
		guid, _ := hex.DecodeString(c.GUID)
		got, err := s.inventoryElement(tx, user, index[string(guid)], nil, false)
		if err != nil {
			t.Fatal(c.Item, err)
		}
		want, _ := hex.DecodeString(c.Element)
		// Strength and timestamps differ outside this step; compare exactly
		// the fields wear.inject writes: each part's and the root's
		// condition, depreciation and kind.
		w := assets.Wear[c.Item]
		offsets := [][3]int{w.Root}
		for _, p := range w.Parts {
			var at [3]int
			for k := range at {
				_ = json.Unmarshal(p[k+1], &at[k])
			}
			offsets = append(offsets, at)
		}
		checked := 0
		for _, at := range offsets {
			for _, off := range at {
				if off < 0 {
					continue
				}
				checked++
				if !bytes.Equal(got[off:off+4], want[off:off+4]) {
					t.Errorf("%s @%d: go % x, baseline % x", c.Item, off, got[off:off+4], want[off:off+4])
				}
			}
		}
		if checked == 0 || len(got) != len(want) {
			t.Errorf("%s: %d wear fields, %d/%d bytes", c.Item, checked, len(got), len(want))
		}
	}
}
