package main

import (
	"database/sql"
	_ "embed"
	"errors"
	"slices"
	"sync"
)

//go:embed box_data.json.gz
var boxData []byte

// boxSpec is what opening one box grants (testdata/export_boxes.py).
type boxSpec struct {
	Content string `json:"content"`
	Qty     int    `json:"qty"`
	Stack   bool   `json:"stack"`
	Amount  int    `json:"amount"`
}

var loadBoxes = sync.OnceValues(func() (map[string]boxSpec, error) {
	var boxes map[string]boxSpec
	err := decodeGzipJSON(boxData, &boxes)
	return boxes, err
})

// openBox is the box branch of handlers._use_item: one box is spent and its
// contents enter the backpack with their purchase semantics. The reply
// refreshes (or removes) the box; the contents are pushed as 4/22.
// spendOne takes one piece of a box or kit; ok is false when none is left.
func spendOne(tx *sql.Tx, user int64, i packItem, now int64) (left int64, ok bool, err error) {
	count := itemUnits(i)
	if i.owned {
		if err := tx.QueryRow("SELECT count FROM inventory WHERE userid=? AND guid=?", user, []byte(i.guid)).Scan(&count); err != nil {
			return 0, false, err
		}
	}
	if count < 1 {
		return 0, false, nil
	}
	left = count - 1
	switch {
	case i.owned && left > 0:
		_, err = tx.Exec("UPDATE inventory SET count=? WHERE userid=? AND guid=?", left, user, []byte(i.guid))
	case i.owned:
		_, err = tx.Exec("DELETE FROM inventory WHERE userid=? AND guid=?", user, []byte(i.guid))
	default:
		_, err = tx.Exec("INSERT INTO template_count(userid,guid,count) VALUES(?,?,?) ON CONFLICT(userid,guid) DO UPDATE SET count=excluded.count", user, []byte(i.guid), left)
		if err == nil && left == 0 {
			_, err = tx.Exec("INSERT OR REPLACE INTO discarded(userid,guid,at) VALUES(?,?,?)", user, []byte(i.guid), now)
		}
	}
	return left, err == nil, err
}

func (s *service) openBox(tx *sql.Tx, user int64, i packItem, spec boxSpec, now int64) ([]byte, []serverPush, error) {
	content := s.catalog.backpack.Factory[spec.Content]
	if content == nil {
		return append(object(800), 0, 0, 0), nil, nil
	}
	left, ok, err := spendOne(tx, user, i, now)
	if err != nil || !ok {
		return append(object(800), 0, 0, 0), nil, err
	}
	elements, err := s.deliverPurchase(tx, user, content, shopItem{Qty: spec.Qty, Length: spec.Amount, Stack: spec.Stack}, 0, now)
	if err != nil {
		return nil, nil, err
	}
	i.count = left
	box, err := s.inventoryElement(tx, user, i, nil, true)
	if err != nil {
		return nil, nil, errors.Join(err, errors.New("cannot encode the opened box"))
	}
	reply := append(append(object(800), 0), array61([][]byte{box})...)
	if left == 0 {
		reply = append(le.AppendUint16(append(reply, 6), 1), i.guid...)
	} else {
		reply = append(reply, 0)
	}
	return reply, []serverPush{itemsPush(elements)}, nil
}

//go:embed kit_data.json.gz
var kitData []byte

var loadKits = sync.OnceValues(func() (map[string][]boxSpec, error) {
	var kits map[string][]boxSpec
	err := decodeGzipJSON(kitData, &kits)
	return kits, err
})

// openKit is the kit branch of handlers._use_item (rod, float, feeder,
// lure and bait kits): one kit is spent and every content enters the
// backpack. The reply carries the contents and the remaining kit (or its
// removal); the contents are also pushed as 4/22.
func (s *service) openKit(tx *sql.Tx, user int64, i packItem, kit []boxSpec, now int64) ([]byte, []serverPush, error) {
	for _, part := range kit {
		if s.catalog.backpack.Factory[part.Content] == nil {
			return append(object(800), 0, 0, 0), nil, nil
		}
	}
	left, ok, err := spendOne(tx, user, i, now)
	if err != nil || !ok {
		return append(object(800), 0, 0, 0), nil, err
	}
	// Bait contents join the starter baits, which become real stacks first.
	if slices.ContainsFunc(kit, func(p boxSpec) bool { return s.accounts.classes[p.Content] == 27 }) {
		var starter string
		if err = tx.QueryRow("SELECT starter_bait FROM accounts WHERE userid=?", user).Scan(&starter); err != nil {
			return nil, nil, err
		}
		if starter != "bloodworm" {
			starter = "worm_01"
		}
		if err = s.prepareBaits(tx, user, starter); err != nil {
			return nil, nil, err
		}
	}
	var added [][]byte
	for _, part := range kit {
		t := s.catalog.backpack.Factory[part.Content]
		// A content with a serving amount is that many separate pieces.
		n := 1
		item := shopItem{Qty: part.Qty, Length: part.Amount, Stack: part.Stack}
		if part.Amount > 0 && !part.Stack {
			n, item.Qty = max(1, part.Qty), 1
		}
		for range n {
			elements, err := s.deliverPurchase(tx, user, t, item, 0, now)
			if err != nil {
				return nil, nil, err
			}
			added = append(added, elements...)
		}
	}
	reply := append(object(800), array61(added)...)
	if left > 0 {
		i.count = left
		box, err := s.inventoryElement(tx, user, i, nil, true)
		if err != nil {
			return nil, nil, err
		}
		reply = append(append(reply, array61([][]byte{box})...), 0)
	} else {
		reply = append(le.AppendUint16(append(reply, 0, 6), 1), i.guid...)
	}
	return reply, []serverPush{itemsPush(added)}, nil
}
