package main

import (
	"bytes"
	"database/sql"
	_ "embed"
	"errors"
	"fmt"
	"slices"
	"sync"
	"time"
)

//go:embed lure_hook_data.json.gz
var lureHookData []byte

// stateNow is pinned in comparisons with the baseline.
var stateNow = time.Now

type nestedHook struct {
	Raw         []byte
	GUID, Owner int
	Ticks       int
	Cond        [3]int
}

type lureHookAssets struct {
	Hooks map[string]nestedHook
	Lures map[string]struct {
		Defaults []string
		Spans    [][2]int
	}
}

var loadLureHooks = sync.OnceValues(func() (lureHookAssets, error) {
	var a lureHookAssets
	err := decodeGzipJSON(lureHookData, &a)
	return a, err
})

// applyLureHooks is items._apply_lure_hooks for an owned lure: a saved slot
// shows its mounted hook (owned by the lure, with the slot's wear) or the
// null array item of an emptied slot. Run it after every fixed-offset
// rewrite; the spans precede the lure's GUID, parent and timestamp fields.
func applyLureHooks(tx *sql.Tx, user int64, i packItem, b []byte, touch bool) ([]byte, error) {
	if !i.owned || i.tpl == nil {
		return b, nil
	}
	a, err := loadLureHooks()
	if err != nil {
		return nil, err
	}
	lure, ok := a.Lures[i.tpl.ID]
	if !ok {
		return b, nil
	}
	rows, err := tx.Query("SELECT slot,hook_guid,hook_item FROM lure_hooks WHERE userid=? AND lure_guid=? ORDER BY slot DESC", user, []byte(i.guid))
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	type saved struct {
		slot int
		guid []byte
		item string
	}
	var hooks []saved
	for rows.Next() {
		var h saved
		if err = rows.Scan(&h.slot, &h.guid, &h.item); err != nil {
			return nil, err
		}
		if h.slot >= 0 && h.slot < len(lure.Spans) {
			hooks = append(hooks, h)
		}
	}
	if err = rows.Err(); err != nil {
		return nil, err
	}
	rows.Close()
	// Highest slot first, so the earlier spans keep their offsets.
	for _, h := range hooks {
		part := []byte{0}
		if t, ok := a.Hooks[h.item]; ok && len(h.guid) == 16 {
			part = bytes.Clone(t.Raw)
			copy(part[t.GUID:], h.guid)
			copy(part[t.Owner+1:], i.guid) // after the field's presence byte
			value, _, err := partCondition(tx, user, i.guid, fmt.Sprintf("lure.hook.%d", h.slot))
			if err != nil {
				return nil, err
			}
			setCondition(part, t.Cond, value)
			if touch {
				le.PutUint64(part[t.Ticks:], fishRevision())
			}
		}
		span := lure.Spans[h.slot]
		b = slices.Concat(b[:span[0]], part, b[span[1]:])
	}
	return b, nil
}

// lureHookArgs is handlers.lure_hook_args: [container, lure, hook container
// or legacy slot, hook, native slot or null].
func lureHookArgs(args []byte) (lure, hook []byte, slot int, native, ok bool) {
	if len(args) < 2 || args[0] != 5 {
		return
	}
	var ints []int32
	var guids [][]byte
	pos := 2
	for n := range 5 {
		if pos >= len(args) {
			return
		}
		marker := args[pos]
		pos++
		switch {
		case marker == 0x0c && (n == 1 || n == 3) && pos+16 <= len(args):
			guids = append(guids, args[pos:pos+16])
			pos += 16
		case (marker == 0x0d || marker == 0x10 || marker == 0x13) && n != 1 && n != 3 && pos+4 <= len(args):
			ints = append(ints, int32(le.Uint32(args[pos:])))
			pos += 4
		case marker == 0 && n == 4:
		default:
			return
		}
	}
	slot = int(ints[1])
	if native = len(ints) == 3; native {
		slot = int(ints[2])
	}
	return guids[0], guids[1], slot, native, true
}

// lureHookTargetSlot is handlers.lure_hook_target_slot for legacy requests
// without a native slot. A slot without a saved row still holds its factory hook.
func lureHookTargetSlot(count, want int, records map[int]string) int {
	taken := func(slot int) bool {
		item, ok := records[slot]
		return !ok || item != ""
	}
	if want >= 0 && want < count && !taken(want) {
		return want
	}
	for slot := range count {
		if !taken(slot) {
			return slot
		}
	}
	if want >= 0 && want < count {
		return want
	}
	return 0
}

// transferHookWear is wear.transfer_hook between a hook's own GUID and a lure slot.
func transferHookWear(tx *sql.Tx, user int64, src, srcPart, dst, dstPart string, keep bool, now int64) error {
	var used float64
	var broken bool
	err := tx.QueryRow("SELECT used,broken FROM item_wear WHERE userid=? AND owner_guid=? AND part=?", user, []byte(src), srcPart).Scan(&used, &broken)
	switch {
	case errors.Is(err, sql.ErrNoRows):
		_, err = tx.Exec("DELETE FROM item_wear WHERE userid=? AND owner_guid=? AND part=?", user, []byte(dst), dstPart)
	case err == nil:
		_, err = tx.Exec(`INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,?,?,?,?,?)
            ON CONFLICT(userid,owner_guid,part) DO UPDATE SET used=excluded.used,broken=excluded.broken,at=excluded.at`,
			user, []byte(dst), dstPart, used, broken, now)
	}
	if err != nil || keep {
		return err
	}
	_, err = tx.Exec("DELETE FROM item_wear WHERE userid=? AND owner_guid=? AND part=?", user, []byte(src), srcPart)
	return err
}

// restoreItem is inventory.restore_item: the piece returns under its own GUID.
func restoreItem(tx *sql.Tx, user int64, guid, item string, now int64) error {
	res, err := tx.Exec("UPDATE inventory SET count=count+1 WHERE userid=? AND guid=?", user, []byte(guid))
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n > 0 {
		return nil
	}
	_, err = tx.Exec("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,0,1,?)", user, []byte(guid), item, now)
	return err
}

// swapLureHook handles 15/1 (mount) and 15/2 (remove) on a lure's hook
// slots: a mounted hook leaves the backpack, a removed one returns under
// its GUID, and its wear moves with it. lure_hooks keeps every slot change.
func (s *service) swapLureHook(user int64, sub byte, args []byte) ([]byte, []serverPush, error) {
	lureGUID, hookGUID, slot, native, ok := lureHookArgs(args)
	if !ok {
		return itemReply(nil, nil, nil), nil, nil
	}
	hooks, err := loadLureHooks()
	if err != nil {
		return nil, nil, err
	}
	assets, err := loadRigAssets()
	if err != nil {
		return nil, nil, err
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	stock, err := loadRigStock(tx, user)
	if err != nil {
		return nil, nil, err
	}
	for _, g := range [][]byte{lureGUID, hookGUID} {
		if r, err := stock.rental(string(g)); err != nil || r.grant != "" {
			return nil, nil, errors.New("旅行租借拟饵的钩组由服务端维护，不能拆出为自有配件。")
		}
	}
	items, err := s.readBackpack(tx, user, false)
	if err != nil {
		return nil, nil, err
	}
	index := packIndex(items)
	lure, ok := index[string(lureGUID)]
	if !ok || lure.tpl == nil || s.accounts.classes[lure.tpl.ID] != 17 {
		return nil, nil, errors.New("找不到要更换鱼钩的拟饵")
	}
	defaults := hooks.Lures[lure.tpl.ID].Defaults
	count := len(defaults)
	records := map[int]string{}
	savedGUID := map[int]string{}
	rows, err := tx.Query("SELECT slot,hook_guid,hook_item FROM lure_hooks WHERE userid=? AND lure_guid=?", user, lureGUID)
	if err != nil {
		return nil, nil, err
	}
	for rows.Next() {
		var n int
		var g []byte
		var item string
		if err = rows.Scan(&n, &g, &item); err != nil {
			rows.Close()
			return nil, nil, err
		}
		records[n], savedGUID[n] = item, string(g)
	}
	rows.Close()
	if native && (slot < 0 || slot >= count) {
		// Saved hooks on models without native slots stay removable.
		if _, saved := records[slot]; sub != 2 || slot < 0 || count != 0 || !saved {
			return nil, nil, errors.New("拟饵没有这个鱼钩槽")
		}
	}
	now := stateNow().Unix()
	refresh := []string{string(lureGUID)}
	var removed [][]byte
	if sub == 1 {
		if count <= 0 {
			return nil, nil, errors.New("该拟饵没有可更换的鱼钩槽")
		}
		hook, ok := index[string(hookGUID)]
		if ok && hook.tpl != nil {
			if err = assets.usable(tx, user, hook); err != nil {
				return nil, nil, err
			}
		}
		rods, err := savedRods(tx, user, false)
		if err != nil {
			return nil, nil, err
		}
		if rigParents(rods)[string(hookGUID)] != "" {
			return nil, nil, errors.New("请先从钓组卸下这枚鱼钩")
		}
		if ok && !hook.owned && hook.tpl != nil && s.accounts.classes[hook.tpl.ID] == 12 && itemUnits(hook) > 0 {
			// A starter hook becomes owned stock before its first use.
			if _, err = tx.Exec("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,0,?,?)", user, hookGUID, hook.tpl.ID, itemUnits(hook), now); err != nil {
				return nil, nil, err
			}
			if _, err = tx.Exec("INSERT INTO template_count(userid,guid,count) VALUES(?,?,0) ON CONFLICT(userid,guid) DO UPDATE SET count=0", user, hookGUID); err != nil {
				return nil, nil, err
			}
			if _, err = tx.Exec("INSERT OR REPLACE INTO discarded(userid,guid,at) VALUES(?,?,?)", user, hookGUID, now); err != nil {
				return nil, nil, err
			}
		}
		var item string
		var left int64
		err = tx.QueryRow("SELECT item_id,count FROM inventory WHERE userid=? AND guid=?", user, hookGUID).Scan(&item, &left)
		if errors.Is(err, sql.ErrNoRows) || err == nil && left <= 0 {
			return itemReply(nil, nil, nil), nil, nil
		}
		if err != nil {
			return nil, nil, err
		}
		if s.accounts.classes[item] != 12 {
			return nil, nil, errors.New("只能把鱼钩装到拟饵上")
		}
		var used float64
		var broken bool
		err = tx.QueryRow("SELECT used,broken FROM item_wear WHERE userid=? AND owner_guid=? AND part='hook'", user, hookGUID).Scan(&used, &broken)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return nil, nil, err
		}
		if limit, factor := wearLimit("hook"); err == nil && (broken || used*factor >= limit) {
			return nil, nil, errors.New("鱼钩已损坏，请更换后再使用")
		}
		target := slot
		if !native {
			target = lureHookTargetSlot(count, slot, records)
		}
		part := fmt.Sprintf("lure.hook.%d", target)
		if old, saved := records[target]; !saved || old != "" {
			if !native {
				return nil, nil, errors.New("拟饵的鱼钩槽已满，请先卸下要更换的鱼钩")
			}
			// A native request names the slot, so its hook returns intact.
			oldGUID, oldItem := savedGUID[target], old
			if !saved {
				oldGUID, oldItem = lureHookGUID(lure, target), defaults[target]
			}
			if err = restoreItem(tx, user, oldGUID, oldItem, now); err != nil {
				return nil, nil, err
			}
			if err = transferHookWear(tx, user, string(lureGUID), part, oldGUID, "hook", false, now); err != nil {
				return nil, nil, err
			}
			refresh = append(refresh, oldGUID)
		}
		mounted := string(hookGUID)
		if left > 1 {
			// One hook splits off the stack and is consumed into the slot.
			mounted = string(randomBytes(16))
			_, err = tx.Exec("UPDATE inventory SET count=count-1 WHERE userid=? AND guid=?", user, hookGUID)
		} else {
			_, err = tx.Exec("DELETE FROM inventory WHERE userid=? AND guid=?", user, hookGUID)
			for _, t := range stock.meta {
				if err == nil {
					_, err = tx.Exec("DELETE FROM "+t+" WHERE userid=? AND guid=?", user, hookGUID)
				}
			}
		}
		if err != nil {
			return nil, nil, err
		}
		if err = transferHookWear(tx, user, string(hookGUID), "hook", string(lureGUID), part, mounted != string(hookGUID), now); err != nil {
			return nil, nil, err
		}
		if _, err = tx.Exec("INSERT OR REPLACE INTO lure_hooks(userid,lure_guid,slot,hook_guid,hook_item,at) VALUES(?,?,?,?,?,?)",
			user, lureGUID, target, []byte(mounted), item, now); err != nil {
			return nil, nil, err
		}
		if left > 1 {
			refresh = append(refresh, string(hookGUID))
		}
		removed = [][]byte{[]byte(mounted)}
	} else {
		target, restored := -1, ""
		for n, item := range records {
			if savedGUID[n] == string(hookGUID) && item != "" && (target < 0 || n < target) {
				target, restored = n, item
			}
		}
		if native && target >= 0 && target != slot {
			return nil, nil, errors.New("鱼钩与请求槽位不一致")
		}
		if target < 0 {
			// A saved empty slot is already detached; its factory GUID must
			// not mint another hook.
			for n := range count {
				if _, saved := records[n]; !saved && lureHookGUID(lure, n) == string(hookGUID) {
					if native && n != slot {
						return nil, nil, errors.New("鱼钩与请求槽位不一致")
					}
					target, restored = n, defaults[n]
					break
				}
			}
		}
		if target >= 0 && restored != "" {
			if err = restoreItem(tx, user, string(hookGUID), restored, now); err != nil {
				return nil, nil, err
			}
			if err = transferHookWear(tx, user, string(lureGUID), fmt.Sprintf("lure.hook.%d", target), string(hookGUID), "hook", false, now); err != nil {
				return nil, nil, err
			}
			if _, err = tx.Exec("INSERT OR REPLACE INTO lure_hooks(userid,lure_guid,slot,hook_guid,hook_item,at) VALUES(?,?,?,X'','',?)",
				user, lureGUID, target, now); err != nil {
				return nil, nil, err
			}
			refresh = append(refresh, string(hookGUID))
		}
	}
	elements, err := s.parentedElements(tx, user, refresh)
	if err != nil {
		return nil, nil, err
	}
	if len(elements) != len(refresh) {
		return nil, nil, errors.New("鱼钩更换结果无法编码，请重试")
	}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	return itemReply(elements, nil, removed), []serverPush{itemsPush(elements)}, nil
}
