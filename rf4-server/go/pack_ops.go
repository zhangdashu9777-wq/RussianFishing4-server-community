package main

import (
	"database/sql"
	"slices"
	"time"
)

const itemFlagSchema = `CREATE TABLE IF NOT EXISTS item_flag(userid INTEGER NOT NULL,guid BLOB NOT NULL,favorite INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(userid,guid));`

// applyFavorite is items.apply_favorite: bit 0 of the element's final
// dbgaheblmei flags is the player's "favorite" star.
func applyFavorite(tx *sql.Tx, user int64, guid string, b []byte) error {
	if len(b) < 2 {
		return nil
	}
	var favorite bool
	err := tx.QueryRow("SELECT favorite FROM item_flag WHERE userid=? AND guid=?", user, []byte(guid)).Scan(&favorite)
	if err != nil && err != sql.ErrNoRows {
		return err
	}
	flags := le.Uint16(b[len(b)-2:]) &^ 1
	if favorite {
		flags |= 1
	}
	le.PutUint16(b[len(b)-2:], flags)
	return nil
}

// packArgs is handlers.parse_pack_op: typed Int32s and one GUID array.
func packArgs(args []byte) ([]int32, [][]byte) {
	var nums []int32
	var guids [][]byte
	for pos := 2; pos < len(args); {
		marker := args[pos]
		pos++
		switch marker {
		case 0x0d, 0x10, 0x13:
			if pos+4 > len(args) {
				return nums, guids
			}
			nums = append(nums, int32(le.Uint32(args[pos:])))
			pos += 4
		case 0x06:
			if pos+2 > len(args) {
				return nums, guids
			}
			n := int(le.Uint16(args[pos:]))
			pos += 2
			for range n {
				if pos+16 > len(args) {
					break
				}
				guids = append(guids, append([]byte(nil), args[pos:pos+16]...))
				pos += 16
			}
		case 0x00:
		default:
			return nums, guids
		}
	}
	return nums, guids
}

func itemReply(added, updated [][]byte, removed [][]byte) []byte {
	out := object(800)
	for _, list := range [][][]byte{added, updated} {
		if len(list) > 0 {
			out = append(out, array61(list)...)
		} else {
			out = append(out, 0)
		}
	}
	if len(removed) == 0 {
		return append(out, 0)
	}
	out = le.AppendUint16(append(out, 6), uint16(len(removed)))
	for _, g := range removed {
		out = append(out, g...)
	}
	return out
}

// toggleFavorite handles 4/9: each item's star flips against the saved
// state, and the refreshed cards also go out as 4/22.
func (s *service) toggleFavorite(user int64, args []byte) ([]byte, []serverPush, error) {
	_, guids := packArgs(args)
	if len(guids) == 0 {
		return itemReply(nil, nil, nil), nil, nil
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	for _, g := range guids {
		var current bool
		if err := tx.QueryRow("SELECT favorite FROM item_flag WHERE userid=? AND guid=?", user, g).Scan(&current); err != nil && err != sql.ErrNoRows {
			return nil, nil, err
		}
		if _, err := tx.Exec(`INSERT INTO item_flag(userid,guid,favorite) VALUES(?,?,?) ON CONFLICT(userid,guid) DO UPDATE SET favorite=excluded.favorite`,
			user, g, !current); err != nil {
			return nil, nil, err
		}
	}
	var keys []string
	for _, g := range guids {
		keys = append(keys, string(g))
	}
	push, err := s.elementsPush(tx, user, keys)
	if err != nil {
		return nil, nil, err
	}
	// The reply carries the same parented elements as the 4/22 refresh.
	var elements [][]byte
	if n := int(le.Uint16(push.payload[4:])); n > 0 {
		fresh, err := s.elementsPush(tx, user, keys)
		if err != nil {
			return nil, nil, err
		}
		elements = [][]byte{fresh.payload[6 : len(fresh.payload)-1]}
	}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	if len(elements) == 0 {
		return itemReply(nil, nil, nil), []serverPush{push}, nil
	}
	reply := append(append(object(800), le.AppendUint16([]byte{3, 2, '6', '1'}, le.Uint16(push.payload[4:]))...), elements[0]...)
	return append(reply, 0, 0), []serverPush{push}, nil
}

// dropItems handles 4/7 (container, GUIDs): owned stacks are deleted,
// starter items are marked discarded and keepnet fish released. Every
// dropped piece also leaves rigs, equipment slots and the held rod.
func (s *service) dropItems(user int64, args []byte) ([]byte, error) {
	nums, guids := packArgs(args)
	if len(guids) == 0 {
		return itemReply(nil, nil, nil), nil
	}
	container := int32(-1)
	if len(nums) > 0 {
		container = nums[0]
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	items, err := s.readBackpack(tx, user, false)
	if err != nil {
		return nil, err
	}
	index := packIndex(items)
	stock, err := loadRigStock(tx, user)
	if err != nil {
		return nil, err
	}
	now := time.Now().Unix()
	var removed [][]byte
	for _, g := range guids {
		i, ok := index[string(g)]
		switch {
		case ok && i.owned:
			if i.tpl != nil {
				if el, err := s.inventoryElement(tx, user, i, nil, false); err == nil {
					removed = append(removed, el)
				}
			}
			if _, err = tx.Exec("DELETE FROM inventory WHERE userid=? AND guid=?", user, g); err != nil {
				return nil, err
			}
			for _, t := range stock.meta {
				if _, err = tx.Exec("DELETE FROM "+t+" WHERE userid=? AND guid=?", user, g); err != nil {
					return nil, err
				}
			}
		case ok || s.starterGUID(string(g)):
			if _, err = tx.Exec("INSERT OR REPLACE INTO discarded(userid,guid,at) VALUES(?,?,?)", user, g, now); err != nil {
				return nil, err
			}
		case container == 5:
			if _, err = tx.Exec("DELETE FROM corf WHERE userid=? AND guid=?", user, g); err != nil {
				return nil, err
			}
		}
	}
	rods, err := savedRods(tx, user, false)
	if err != nil {
		return nil, err
	}
	var touched []string
	for _, g := range guids {
		for _, key := range sortedRodKeys(rods) {
			if r := rods[key]; r.remove(string(g)) {
				if err = r.save(tx, user); err != nil {
					return nil, err
				}
				if !slices.Contains(touched, key) {
					touched = append(touched, key)
				}
			}
		}
		for _, q := range []string{"DELETE FROM rod_rigs WHERE userid=? AND rod_guid=?",
			"UPDATE equipment_slots SET guid=NULL WHERE userid=? AND guid=?", "DELETE FROM held_rod WHERE userid=? AND guid=?"} {
			if _, err = tx.Exec(q, user, g); err != nil {
				return nil, err
			}
		}
	}
	if len(touched) > 0 {
		after, err := s.readBackpack(tx, user, false)
		if err != nil {
			return nil, err
		}
		left := packIndex(after)
		for _, key := range touched {
			if i, ok := left[key]; ok && i.tpl != nil {
				el, err := s.inventoryElement(tx, user, i, nil, true)
				if err != nil {
					return nil, err
				}
				removed = append(removed, el)
			}
		}
	}
	if err = tx.Commit(); err != nil {
		return nil, err
	}
	return itemReply(nil, removed, guids), nil
}

func sortedRodKeys(rods map[string]*rodSave) []string {
	keys := make([]string, 0, len(rods))
	for k := range rods {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	return keys
}

// starterGUID reports a captured starter-backpack item, including starter
// bait that is materialized only when the backpack is first normalized.
func (s *service) starterGUID(g string) bool {
	for _, list := range s.catalog.backpack.Starter {
		for _, t := range list {
			if string(t.Raw[t.GUID:t.GUID+16]) == g {
				return true
			}
		}
	}
	return false
}
