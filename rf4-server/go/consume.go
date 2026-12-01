package main

import (
	"database/sql"
	"maps"
	"slices"
	"time"
)

// consumeRigStock uses up one unit of each rig piece of class: bait (27) in
// a slot this rig type shows after a landed fish, a PVA stick (30) on every
// retrieve. The mounted piece is the current one; like the official auto
// rebait the unit comes from free backpack stock of the same item, and only
// without stock is the mounted piece itself spent. A spent piece leaves every
// rig. It returns the 4/22 refresh and 4/21 removal pushes.
func (s *service) consumeRigStock(user int64, rod []byte, class int) ([]serverPush, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	// Starter bait is normalized only when stock is searched, as in the baseline.
	items, err := s.readBackpack(tx, user, false)
	if err != nil {
		return nil, err
	}
	index := packIndex(items)
	rods, err := savedRods(tx, user, true)
	if err != nil {
		return nil, err
	}
	r := rods[string(rod)]
	if r == nil {
		return nil, nil
	}
	casts := s.catalog.castRules()
	var targets []packItem
	for _, c := range r.comps {
		g := string(c.guid[:])
		if int(c.class) != class || class == 27 && !casts.visible(r.kind, int(c.slot)) {
			continue
		}
		i, ok := index[g]
		if !ok || i.tpl == nil || i.tpl.ID == "" || itemUnits(i) <= 0 || slices.ContainsFunc(targets, func(t packItem) bool { return t.guid == g }) {
			continue
		}
		targets = append(targets, i)
	}
	if len(targets) == 0 {
		return nil, nil
	}
	stock, err := loadRigStock(tx, user)
	if err != nil {
		return nil, err
	}
	prepared := false
	var attached, materialized map[string]bool
	// spare is the free stack of the same item with the most units, else a
	// starter-backpack copy that still has some.
	spare := func(i packItem) (packItem, bool, error) {
		if !prepared {
			prepared = true
			if items, err = s.backpackItems(tx, user); err != nil {
				return packItem{}, false, err
			}
			if rods, err = savedRods(tx, user, true); err != nil {
				return packItem{}, false, err
			}
			attached = map[string]bool{}
			for _, other := range rods {
				maps.Copy(attached, other.links())
			}
			if materialized, err = templateBaits(tx, user); err != nil {
				return packItem{}, false, err
			}
		}
		var best packItem
		found := false
		for _, o := range items {
			if !o.owned || o.tpl == nil || o.tpl.ID != i.tpl.ID || o.guid == i.guid || attached[o.guid] || o.count <= 0 {
				continue
			}
			if !found || o.count > best.count {
				best, found = o, true
			}
		}
		if found {
			return best, true, nil
		}
		for _, o := range items {
			if !o.owned && o.tpl != nil && o.tpl.ID == i.tpl.ID && o.guid != i.guid && !attached[o.guid] && !materialized[o.guid] && itemUnits(o) > 0 {
				return o, true, nil
			}
		}
		return packItem{}, false, nil
	}
	// take removes one unit and returns what is left.
	take := func(i packItem) (int64, error) {
		if !i.owned {
			left := max(0, itemUnits(i)-1)
			if _, err := tx.Exec("INSERT INTO template_count(userid,guid,count) VALUES(?,?,?) ON CONFLICT(userid,guid) DO UPDATE SET count=excluded.count", user, []byte(i.guid), left); err != nil {
				return 0, err
			}
			if left <= 0 {
				_, err := tx.Exec("INSERT OR REPLACE INTO discarded(userid,guid,at) VALUES(?,?,?)", user, []byte(i.guid), time.Now().Unix())
				return 0, err
			}
			return left, nil
		}
		var count int64
		if err := tx.QueryRow("SELECT count FROM inventory WHERE userid=? AND guid=?", user, []byte(i.guid)).Scan(&count); err != nil {
			return 0, err
		}
		if count-1 > 0 {
			_, err := tx.Exec("UPDATE inventory SET count=? WHERE userid=? AND guid=?", count-1, user, []byte(i.guid))
			return count - 1, err
		}
		if _, err := tx.Exec("DELETE FROM inventory WHERE userid=? AND guid=?", user, []byte(i.guid)); err != nil {
			return 0, err
		}
		for _, t := range stock.meta {
			if _, err := tx.Exec("DELETE FROM "+t+" WHERE userid=? AND guid=?", user, []byte(i.guid)); err != nil {
				return 0, err
			}
		}
		return 0, nil
	}
	var refresh, removed []string
	for _, i := range targets {
		source := i
		// A legacy mounted stack pays for itself; otherwise stock pays first.
		if !(class == 27 && i.owned && i.count > 1) && (class == 30 || i.owned) {
			o, ok, err := spare(i)
			if err != nil {
				return nil, err
			}
			if ok {
				source = o
			}
		}
		left, err := take(source)
		if err != nil {
			return nil, err
		}
		switch {
		case left > 0:
			refresh = append(refresh, source.guid)
		case source.guid != i.guid:
			removed = append(removed, source.guid)
		default:
			for _, other := range rods {
				if other.remove(i.guid) {
					if err := other.save(tx, user); err != nil {
						return nil, err
					}
				}
			}
			removed = append(removed, i.guid)
		}
	}
	var pushes []serverPush
	if len(refresh) > 0 {
		push, err := s.elementsPush(tx, user, refresh)
		if err != nil {
			return nil, err
		}
		pushes = append(pushes, push)
	}
	if len(removed) > 0 {
		ids := le.AppendUint16([]byte{3, 3, '5', '2', '4', 1, 0, 6}, uint16(len(removed)))
		for _, g := range removed {
			ids = append(ids, g...)
		}
		pushes = append(pushes, serverPush{4, 21, append(ids, 1)})
		// Rebuild the rig on the client so the hook keeps no spent piece.
		push, err := s.elementsPush(tx, user, []string{string(rod)})
		if err != nil {
			return nil, err
		}
		pushes = append(pushes, push)
	}
	return pushes, tx.Commit()
}

// templateBaits are starter-backpack baits already materialized as stacks.
func templateBaits(tx *sql.Tx, user int64) (map[string]bool, error) {
	rows, err := tx.Query("SELECT guid FROM inventory_template_baits WHERE userid=?", user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]bool{}
	for rows.Next() {
		var g []byte
		if err := rows.Scan(&g); err != nil {
			return nil, err
		}
		out[string(g)] = true
	}
	return out, rows.Err()
}

// elementsPush is a 4/22 refresh of these backpack items with their rig parents.
func (s *service) elementsPush(tx *sql.Tx, user int64, guids []string) (serverPush, error) {
	elements, err := s.parentedElements(tx, user, guids)
	if err != nil {
		return serverPush{}, err
	}
	return itemsPush(elements), nil
}

// parentedElements are the touched backpack elements of the GUIDs still
// present, each with its rig parent.
func (s *service) parentedElements(tx *sql.Tx, user int64, guids []string) ([][]byte, error) {
	items, err := s.readBackpack(tx, user, false)
	if err != nil {
		return nil, err
	}
	index := packIndex(items)
	rods, err := savedRods(tx, user, false)
	if err != nil {
		return nil, err
	}
	parents := rigParents(rods)
	var elements [][]byte
	for _, g := range guids {
		i, ok := index[g]
		if !ok || i.tpl == nil {
			continue
		}
		el, err := s.inventoryElement(tx, user, i, nil, true)
		if err != nil {
			return nil, err
		}
		elements = append(elements, rigParentElement(el, i, parents[g], rods, true))
	}
	return elements, nil
}
