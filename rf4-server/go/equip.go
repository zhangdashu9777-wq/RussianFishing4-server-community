package main

import (
	"bytes"
	"database/sql"
	"errors"
	"time"
)

func slotReply(slot int, guid string) []byte {
	b := le.AppendUint16(object(136), uint16(slot))
	var raw [16]byte
	copy(raw[:], guid)
	return append(b, raw[:]...)
}

// The held-rod pointer survives removing the shortcut. An explicit empty slot
// is persisted as NULL so scene initialization does not restore a default.
func (s *service) equip(user int64, sub byte, args []byte) ([]byte, []serverPush, error) {
	invalid := errors.New("装备槽位参数无效。")
	if len(args) < 7 || args[1] != 0 || (args[2] != 13 && args[2] != 16 && args[2] != 19) {
		return nil, nil, invalid
	}
	slot := int(le.Uint32(args[3:]))
	if slot > 65535 {
		return nil, nil, invalid
	}
	rest := args[7:]
	selected := ""
	if sub == 2 {
		if args[0] != 2 || len(rest) < 17 || rest[0] != 12 {
			return nil, nil, invalid
		}
		selected = string(rest[1:17])
		rest = rest[17:]
	} else if args[0] != 1 {
		return nil, nil, invalid
	}
	if len(rest) > 1 || len(rest) == 1 && rest[0] > 1 {
		return nil, nil, invalid
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	items, err := s.backpackItems(tx, user)
	if err != nil {
		return nil, nil, err
	}
	byGUID := make(map[string]packItem, len(items))
	for _, i := range items {
		byGUID[i.guid] = i
	}
	slots, err := s.equippedSlots(tx, user)
	if err != nil {
		return nil, nil, err
	}
	previous := slots[slot]
	i := byGUID[selected]
	garment := slot >= 5 && slot <= 10
	if sub == 2 {
		if slot == 4 && (i.tpl == nil || i.tpl.Rod == nil) {
			// Older clients can send a retired template GUID after login.
			r := castReader{tx, user, &s.catalog.cast, s.accounts.classes}
			held, e := r.fallbackRod()
			if e != nil {
				return nil, nil, e
			}
			current := byGUID[string(held)]
			if current.tpl == nil || current.tpl.Rod == nil {
				current = packItem{}
				for _, candidate := range items {
					if candidate.tpl != nil && candidate.tpl.Rod != nil {
						current = candidate
						break
					}
				}
			}
			return slotReply(slot, current.guid), nil, tx.Commit()
		}
		if i.tpl == nil {
			return nil, nil, errors.New("背包中没有这件装备。")
		}
		if (garment || i.tpl.Slot != 0) && i.tpl.Slot != slot {
			return nil, nil, errors.New("此服装不能装备到这个位置。")
		}
	}
	now := time.Now().Unix()
	var stored []byte
	if selected != "" {
		stored = []byte(selected)
	}
	if _, err = tx.Exec("INSERT INTO equipment_slots(userid,slot,guid,at) VALUES(?,?,?,?) ON CONFLICT(userid,slot) DO UPDATE SET guid=excluded.guid,at=excluded.at", user, slot, stored, now); err != nil {
		return nil, nil, err
	}
	slots[slot] = selected
	var elements [][]byte
	if i.tpl != nil && i.tpl.Rod != nil {
		if _, err = tx.Exec("INSERT INTO held_rod(userid,guid,at) VALUES(?,?,?) ON CONFLICT(userid) DO UPDATE SET guid=excluded.guid,at=excluded.at", user, stored, now); err != nil {
			return nil, nil, err
		}
		if slot == 4 && previous != selected {
			elements, err = s.heldRigElements(tx, user, i, byGUID)
			if err != nil {
				return nil, nil, err
			}
		}
	}
	if garment && previous != selected {
		for _, g := range []string{previous, selected} {
			v := byGUID[g]
			if v.tpl == nil {
				continue
			}
			el, e := s.inventoryElement(tx, user, v, slots, false)
			if e != nil {
				return nil, nil, e
			}
			off := v.tpl.Modified
			if v.tpl.Parent < off {
				off += 16 * (int(el[v.tpl.Parent]) - int(v.tpl.Raw[v.tpl.Parent]))
			}
			le.PutUint64(el[off:], fishRevision())
			elements = append(elements, el)
		}
	}
	var pushes []serverPush
	if len(elements) > 0 {
		pushes = []serverPush{itemsPush(elements)}
	}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	return slotReply(slot, selected), pushes, nil
}

func (s *service) heldRigElements(tx *sql.Tx, user int64, rod packItem, items map[string]packItem) ([][]byte, error) {
	r := castReader{tx, user, &s.catalog.cast, s.accounts.classes}
	info, err := r.item([]byte(rod.guid))
	if err != nil {
		return nil, err
	}
	rig, err := r.rig([]byte(rod.guid), info)
	if err != nil {
		return nil, err
	}
	var links [][]byte
	for _, c := range rig.comps {
		links = append(links, c.id)
	}
	links = append(links, rig.line, rig.reel)
	seen := map[string]bool{rod.guid: true}
	var out [][]byte
	for _, g := range links {
		i := items[string(g)]
		if i.tpl == nil || seen[i.guid] {
			continue
		}
		seen[i.guid] = true
		el, err := s.inventoryElement(tx, user, i, nil, false)
		if err != nil {
			return nil, err
		}
		le.PutUint64(el[i.tpl.Modified:], fishRevision())
		off := i.tpl.Parent
		end := off + 1
		if el[off] == 1 {
			end += 16
		}
		b := append(el[:off:off], 1)
		b = append(b, rod.guid...)
		out = append(out, append(b, el[end:]...))
	}
	el, err := s.inventoryElement(tx, user, rod, nil, true)
	if err != nil {
		return nil, err
	}
	return append(out, el), nil
}
func (s *service) selectRod(user int64, args []byte) ([]byte, []serverPush, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	items, err := s.backpackItems(tx, user)
	if err != nil {
		return nil, nil, err
	}
	byID := packIndex(items)
	i := byID[string(firstCastGUID(args))]
	if i.tpl == nil || i.tpl.Rod == nil {
		r := castReader{tx, user, &s.catalog.cast, s.accounts.classes}
		g, err := r.fallbackRod()
		if err != nil {
			return nil, nil, err
		}
		i = byID[string(g)]
		if i.tpl == nil || i.tpl.Rod == nil {
			i = packItem{}
			for _, candidate := range items {
				if candidate.tpl != nil && candidate.tpl.Rod != nil {
					i = candidate
					break
				}
			}
		}
	}
	b := bytes.Clone(s.catalog.heldTemplate)
	clear(b[5:21])
	var pushes []serverPush
	if i.tpl != nil {
		copy(b[5:21], i.guid)
		if _, err = tx.Exec("INSERT INTO held_rod(userid,guid,at) VALUES(?,?,?) ON CONFLICT(userid) DO UPDATE SET guid=excluded.guid,at=excluded.at", user, []byte(i.guid), time.Now().Unix()); err != nil {
			return nil, nil, err
		}
		els, err := s.heldRigElements(tx, user, i, byID)
		if err != nil {
			return nil, nil, err
		}
		pushes = []serverPush{itemsPush(els)}
	}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	return b, pushes, nil
}
