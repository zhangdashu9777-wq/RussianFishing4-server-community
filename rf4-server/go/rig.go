package main

import (
	"bytes"
	"database/sql"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"maps"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

//go:embed rig_parts.json.gz
var rigPartData []byte

type rigAssets struct {
	Types  map[int]string
	Parts  map[string][]string
	Limits map[string]float64
	Wear   map[string]wearLayout
}

// wearLayout locates wear.inject's fields in one item element: condition,
// depreciation and kind offsets (-1 when absent) of the root and each part.
type wearLayout struct {
	Mode     string
	Root     [3]int
	Parts    [][4]json.RawMessage
	Strength float64
	Hooks    [][2]float64
}

// wearOf is the item's wear layout; a starter item uses its captured GUID.
func (a rigAssets) wearOf(i packItem) (wearLayout, bool) {
	if !i.owned {
		if w, ok := a.Wear[hex.EncodeToString([]byte(i.guid))]; ok {
			return w, true
		}
	}
	if i.tpl == nil {
		return wearLayout{}, false
	}
	w, ok := a.Wear[i.tpl.ID]
	return w, ok
}

var loadRigAssets = sync.OnceValues(func() (rigAssets, error) {
	var a rigAssets
	err := decodeGzipJSON(rigPartData, &a)
	return a, err
})
var emptyRigReply = append(object(800), 0, 0, 0)

type rigRequest struct {
	rod, item, tip        string
	category, slot, value int
}

func readRigRequest(sub byte, b []byte) (rigRequest, error) {
	var q rigRequest
	invalid := errors.New("钓组请求参数无效。")
	if len(b) < 2 || b[1] != 0 {
		return q, invalid
	}
	count := int(b[0])
	rest := b[2:]
	var layout []string
	switch sub {
	case 1, 6:
		layout = []string{"container", "rod", "value"}
	case 2:
		layout = []string{"container", "rod", "container", "part", "slot"}
	case 3:
		layout = []string{"container", "rod", "category", "part", "slot"}
		if count == 4 {
			layout = []string{"container", "rod", "category", "part"}
		}
	case 4:
		layout = []string{"container", "rod"}
	case 5:
		layout = []string{"container", "rod", "tip"}
	case 12, 13, 14, 15:
		layout = []string{"rod", "value"}
	default:
		return q, invalid
	}
	if len(layout) != count {
		return q, invalid
	}
	for _, field := range layout {
		if len(rest) < 1 {
			return q, invalid
		}
		mark := rest[0]
		rest = rest[1:]
		switch field {
		case "rod", "part":
			if field == "part" && sub == 3 && mark == 0 {
				continue
			}
			if mark != 12 || len(rest) < 16 {
				return q, invalid
			}
			g := string(rest[:16])
			rest = rest[16:]
			if field == "rod" {
				q.rod = g
			} else {
				q.item = g
			}
		case "tip":
			if mark != 20 || len(rest) < 1 || int(rest[0])+1 > len(rest) {
				return q, invalid
			}
			n := int(rest[0])
			q.tip = string(rest[1 : 1+n])
			rest = rest[1+n:]
		default:
			if (mark != 13 && mark != 16 && mark != 19) || len(rest) < 4 {
				return q, invalid
			}
			v := int(int32(le.Uint32(rest)))
			rest = rest[4:]
			switch field {
			case "value":
				q.value = v
			case "slot":
				q.slot = v
			case "category":
				q.category = v
			}
		}
	}
	if len(rest) > 1 || len(rest) == 1 && rest[0] > 1 {
		return q, invalid
	}
	return q, nil
}

type rodSave struct {
	guid     string
	kind     int
	modified int64
	name     sql.NullString
	comps    []savedComponent
	extra    map[string]json.RawMessage
}

func savedRods(tx *sql.Tx, user int64, forEdit bool) (map[string]*rodSave, error) {
	rows, err := tx.Query("SELECT rod_guid,rig_type,rig_name,comps,extra,at FROM rod_rigs WHERE userid=?", user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	all := map[string]*rodSave{}
	for rows.Next() {
		r := new(rodSave)
		var g []byte
		var raw, extra string
		if err = rows.Scan(&g, &r.kind, &r.name, &raw, &extra, &r.modified); err != nil {
			return nil, err
		}
		r.comps, err = savedComponents(raw)
		if err == nil {
			err = json.Unmarshal([]byte(extra), &r.extra)
		}
		if err != nil {
			// Keep unrelated items readable when one legacy rig is damaged.
			// An edit needs the full ownership graph before transferring a part.
			if forEdit {
				return nil, err
			}
			continue
		}
		if r.extra == nil {
			r.extra = map[string]json.RawMessage{}
		}
		r.guid = string(g)
		all[r.guid] = r
	}
	return all, rows.Err()
}
func (r *rodSave) link(k string) string {
	var s string
	_ = json.Unmarshal(r.extra[k], &s)
	return string(guidFromHex(s))
}
func (r *rodSave) links() map[string]bool {
	out := map[string]bool{}
	for _, c := range r.comps {
		if c.guid != [16]byte{} {
			out[string(c.guid[:])] = true
		}
	}
	for _, k := range []string{"line", "reel"} {
		if g := r.link(k); g != "" {
			out[g] = true
		}
	}
	return out
}
func (r *rodSave) remove(g string) bool {
	changed := false
	for _, k := range []string{"line", "reel"} {
		if r.link(k) == g {
			r.extra[k] = json.RawMessage("null")
			changed = true
		}
	}
	n := len(r.comps)
	r.comps = slices.DeleteFunc(r.comps, func(c savedComponent) bool { return string(c.guid[:]) == g })
	return changed || len(r.comps) != n
}
func (r *rodSave) save(tx *sql.Tx, user int64) error {
	entries := make([][3]any, 0, len(r.comps))
	for _, c := range r.comps {
		entries = append(entries, [3]any{c.class, hex.EncodeToString(c.guid[:]), c.slot})
	}
	raw, err := json.Marshal(entries)
	if err != nil {
		return err
	}
	extra, err := json.Marshal(r.extra)
	if err != nil {
		return err
	}
	_, err = tx.Exec("UPDATE rod_rigs SET rig_type=?,rig_name=?,comps=?,extra=?,at=? WHERE userid=? AND rod_guid=?", r.kind, r.name, string(raw), string(extra), time.Now().Unix(), user, []byte(r.guid))
	return err
}
func (r *rodSave) detach(q rigRequest) bool {
	if q.item != "" {
		if r.link("line") == q.item || r.link("reel") == q.item {
			return r.remove(q.item)
		}
		if !slices.ContainsFunc(r.comps, func(c savedComponent) bool {
			return string(c.guid[:]) == q.item && (q.slot <= 0 || int(c.slot) == q.slot)
		}) {
			return false
		}
	} else if key := linkField(q.category); key != "" {
		r.extra[key] = json.RawMessage("null")
		return true
	}
	mainHook := false
	n := len(r.comps)
	r.comps = slices.DeleteFunc(r.comps, func(c savedComponent) bool {
		hit := q.item != "" && string(c.guid[:]) == q.item || q.item == "" && int(c.class) == q.category && (q.slot <= 0 || q.slot == int(c.slot))
		if hit && c.class == 12 && c.slot == 250 {
			mainHook = true
		}
		return hit
	})
	if mainHook {
		r.comps = slices.DeleteFunc(r.comps, func(c savedComponent) bool { return c.class == 27 && (c.slot == 350 || c.slot == 351) })
	}
	return n != len(r.comps)
}
func linkField(class int) string {
	switch class {
	case 6:
		return "reel"
	case 11:
		return "line"
	}
	return ""
}
func (a rigAssets) usable(tx *sql.Tx, user int64, i packItem) error {
	parts := a.Parts[i.tpl.ID]
	if !i.owned {
		if original, ok := a.Parts[hex.EncodeToString([]byte(i.guid))]; ok {
			parts = original
		}
	}
	rows, err := tx.Query("SELECT part,used,broken FROM item_wear WHERE userid=? AND owner_guid=?", user, []byte(i.guid))
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var p string
		var used float64
		var broken bool
		if err = rows.Scan(&p, &used, &broken); err != nil {
			return err
		}
		actual := slices.Contains(parts, p)
		limit := a.Limits[p]
		if slot, ok := strings.CutPrefix(p, "lure.hook."); ok {
			index, e := strconv.Atoi(slot)
			if e != nil || index < 0 {
				continue
			}
			var replacement string
			e = tx.QueryRow("SELECT hook_item FROM lure_hooks WHERE userid=? AND lure_guid=? AND slot=?", user, []byte(i.guid), index).Scan(&replacement)
			if e == nil {
				actual = replacement != ""
			} else if e != sql.ErrNoRows {
				return e
			}
			limit = a.Limits["hook"]
		}
		if actual && (broken || limit > 0 && used >= limit) {
			return errors.New("装备已损坏，请维修或更换后再使用。")
		}
	}
	return rows.Err()
}

func rigParents(all map[string]*rodSave) map[string]string {
	parents := map[string]string{}
	for _, rod := range slices.Sorted(maps.Keys(all)) {
		for g := range all[rod].links() {
			if old := all[parents[g]]; old == nil || old.modified <= all[rod].modified {
				parents[g] = rod
			}
		}
	}
	return parents
}
func rigParentElement(el []byte, i packItem, parent string, all map[string]*rodSave, touch bool) []byte {
	if i.tpl.Rod != nil || i.tpl.Slot != 0 {
		return el
	}
	// Replaced lure hooks resize the element before these fields.
	shift := len(el) - len(i.tpl.Raw)
	if touch {
		le.PutUint64(el[i.tpl.Modified+shift:], fishRevision())
	}
	off := i.tpl.Parent + shift
	end := off + 1
	if el[off] != 0 {
		end += 16
		existing := string(el[off+1 : end])
		if existing == parent || parent == "" && all[existing] == nil {
			return el
		}
	} else if parent == "" {
		return el
	}
	b := bytes.Clone(el[:off])
	if parent != "" {
		b = append(b, 1)
		b = append(b, parent...)
	} else {
		b = append(b, 0)
	}
	return append(b, el[end:]...)
}

type rigEdit struct {
	s       *service
	tx      *sql.Tx
	user    int64
	assets  rigAssets
	stock   rigStock
	items   map[string]packItem
	rods    map[string]*rodSave
	before  map[string]bool
	touched map[string]bool
}

func packIndex(items []packItem) map[string]packItem {
	out := make(map[string]packItem, len(items))
	for _, i := range items {
		out[i.guid] = i
	}
	return out
}
func (e *rigEdit) attach(r *rodSave, q rigRequest) (bool, error) {
	i := e.items[q.item]
	if i.tpl == nil || i.tpl.Rod != nil || i.tpl.Slot != 0 || itemUnits(i) <= 0 {
		return false, nil
	}
	if _, err := e.stock.rental(i.guid); err != nil {
		return false, err
	}
	if err := e.assets.usable(e.tx, e.user, i); err != nil {
		return false, err
	}
	class := e.s.accounts.classes[i.tpl.ID]
	link := linkField(class)
	if class <= 0 || class > 255 || link == "" && (q.slot <= 0 || q.slot >= 100000) {
		return false, nil
	}
	g := i.guid
	sameSlot := false
	if link == "" {
		rules, err := shopMetadata()
		if err != nil {
			return false, err
		}
		for _, c := range r.comps {
			if int(c.slot) != q.slot {
				continue
			}
			current := string(c.guid[:])
			sameSlot = current == g
			if mounted := e.items[current].tpl; !sameSlot && mounted != nil && mounted.ID == i.tpl.ID && rules.Items[i.tpl.ID].Stack {
				sameSlot, err = e.stock.splitFrom(current, g)
				if err != nil {
					return false, err
				}
				// A mounted source GUID denotes the actual last unit of the
				// stack. Moving that unit takes precedence over replay matching.
				if sameSlot && rigParents(e.rods)[g] != "" {
					sameSlot = false
				}
				if sameSlot {
					e.touched[g] = true
					g = current
				}
			}
			break
		}
		if !sameSlot && rules.Items[i.tpl.ID].Stack && itemUnits(i) > 1 {
			g, err = e.stock.split(i)
			if err != nil {
				return false, err
			}
			e.touched[i.guid] = true
		}
	}
	for _, other := range e.rods {
		if other == r {
			continue
		}
		previous := other.links()
		if !previous[g] || !other.detach(rigRequest{item: g}) {
			continue
		}
		if err := other.save(e.tx, e.user); err != nil {
			return false, err
		}
		for id := range other.links() {
			delete(previous, id)
		}
		maps.Copy(e.before, previous)
		e.touched[other.guid] = true
	}
	if sameSlot {
		return true, nil
	}
	r.detach(rigRequest{item: g})
	if link != "" {
		r.extra[link], _ = json.Marshal(hex.EncodeToString([]byte(g)))
	} else {
		r.comps = slices.DeleteFunc(r.comps, func(c savedComponent) bool { return int(c.slot) == q.slot })
		r.comps = append(r.comps, savedComponent{byte(class), [16]byte([]byte(g)), int32(q.slot)})
	}
	return true, nil
}
func (e *rigEdit) change(r *rodSave, sub byte, q rigRequest) (bool, error) {
	switch sub {
	case 1:
		if q.value <= 0 || q.value > 255 {
			return false, nil
		}
		r.kind = q.value
		if name := e.assets.Types[q.value]; name != "" {
			r.name = sql.NullString{String: name, Valid: true}
		}
		delete(r.extra, "mount")
	case 2:
		return e.attach(r, q)
	case 3:
		return r.detach(q), nil
	case 4:
		r.extra["reel"] = json.RawMessage("null")
	case 5:
		if e.s.accounts.classes[q.tip] != 56 {
			return false, nil
		}
		r.extra["tip"], _ = json.Marshal(q.tip)
	case 6:
		mount := int32(q.value)
		mask := e.s.catalog.backpack.Mounts[r.kind].Mask
		if mount <= 0 || mount&mask != mount {
			return false, nil
		}
		r.extra["mount"], _ = json.Marshal(mount)
	}
	return true, nil
}

func (s *service) setRigSetting(tx *sql.Tx, user int64, sub byte, q rigRequest) error {
	limits := [...]int{2147483647, 2147483647, 29, 49}
	keys := [...]string{"cjdcmkigbce", "emcfgollbac", "cneblbfjidi", "mbkplnbfajf"}
	if q.value < 0 || q.value > limits[sub-12] {
		return errors.New("钓组设置超出允许范围。")
	}
	items, err := s.readBackpack(tx, user, false)
	if err != nil {
		return err
	}
	i := packIndex(items)[q.rod]
	if i.tpl == nil || i.tpl.Rod == nil || itemUnits(i) <= 0 {
		return errors.New("鱼竿不属于当前账号。")
	}
	id := []byte(q.rod)
	var exists bool
	if err = tx.QueryRow("SELECT EXISTS(SELECT 1 FROM rod_rigs WHERE userid=? AND rod_guid=?)", user, id).Scan(&exists); err != nil {
		return err
	}
	if !exists {
		r := castReader{tx, user, &s.catalog.cast, s.accounts.classes}
		item, err := r.item(id)
		if err != nil {
			return err
		}
		if _, err = r.rig(id, item); err != nil {
			return err
		}
	}
	result, err := tx.Exec(`UPDATE rod_rigs SET extra=json_patch(extra,json_object('settings',json_object(?,?))),at=?
		WHERE userid=? AND rod_guid=?`, keys[sub-12], q.value, time.Now().Unix(), user, id)
	if err != nil {
		return err
	}
	n, err := result.RowsAffected()
	if err == nil && n != 1 {
		return errors.New("找不到这根鱼竿的钓组存档。")
	}
	return err
}

func (s *service) rigCall(user int64, sub byte, args []byte) ([]byte, []serverPush, error) {
	q, err := readRigRequest(sub, args)
	if err != nil {
		return nil, nil, err
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	if sub >= 12 {
		if err = s.setRigSetting(tx, user, sub, q); err != nil {
			return nil, nil, err
		}
		return emptyRigReply, nil, tx.Commit()
	}
	assets, err := loadRigAssets()
	if err != nil {
		return nil, nil, err
	}
	// Snapshot counts before starter materialization and merges so the reply
	// can remove stale cards even when the first RPC after login is a rig edit.
	previous, err := inventoryCounts(tx, user)
	if err != nil {
		return nil, nil, err
	}
	items, err := s.backpackItems(tx, user)
	if err != nil {
		return nil, nil, err
	}
	r := castReader{tx, user, &s.catalog.cast, s.accounts.classes}
	var fallback string
	if sub == 6 {
		g, err := r.fallbackRod()
		if err != nil {
			return nil, nil, err
		}
		fallback = string(g)
	}
	for _, i := range items {
		if i.tpl == nil || i.tpl.Rod == nil || i.owned && i.guid != q.rod && i.guid != fallback {
			continue
		}
		info, err := r.item([]byte(i.guid))
		if err != nil {
			return nil, nil, err
		}
		if _, err = r.rig([]byte(i.guid), info); err != nil {
			return nil, nil, err
		}
	}
	rods, err := savedRods(tx, user, true)
	if err != nil {
		return nil, nil, err
	}
	byGUID := packIndex(items)
	rod := rods[q.rod]
	if rod == nil && (sub == 4 || sub == 6) {
		rod = rods[rigParents(rods)[q.rod]]
	}
	if sub == 6 && rod == nil {
		rod = rods[fallback]
	}
	if rod == nil || byGUID[rod.guid].tpl == nil || byGUID[rod.guid].tpl.Rod == nil {
		return emptyRigReply, nil, nil
	}
	if q.item != "" {
		var target []byte
		err = tx.QueryRow("SELECT target FROM inventory_merges WHERE userid=? AND source=?", user, []byte(q.item)).Scan(&target)
		if err == nil {
			if sub == 3 {
				return emptyRigReply, nil, nil
			}
			q.item = string(target)
		} else if err != sql.ErrNoRows {
			return nil, nil, err
		}
	}
	stock, err := loadRigStock(tx, user)
	if err != nil {
		return nil, nil, err
	}
	edit := rigEdit{s, tx, user, assets, stock, byGUID, rods, rod.links(), map[string]bool{}}
	changed, err := edit.change(rod, sub, q)
	if err != nil {
		return nil, nil, err
	}
	if !changed {
		return emptyRigReply, nil, nil
	}
	if err = rod.save(tx, user); err != nil {
		return nil, nil, err
	}
	return edit.finish(rod, previous)
}
func inventoryCounts(tx *sql.Tx, user int64) (map[string]int64, error) {
	rows, err := tx.Query("SELECT guid,count FROM inventory WHERE userid=?", user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]int64{}
	for rows.Next() {
		var g []byte
		var n int64
		if err = rows.Scan(&g, &n); err != nil {
			return nil, err
		}
		out[string(g)] = n
	}
	return out, rows.Err()
}
func (e *rigEdit) finish(rod *rodSave, previous map[string]int64) ([]byte, []serverPush, error) {
	rules, err := shopMetadata()
	if err != nil {
		return nil, nil, err
	}
	mounted, err := mountedGUIDs(e.tx, e.user)
	if err != nil {
		return nil, nil, err
	}
	after := rod.links()
	for _, g := range slices.Sorted(maps.Keys(e.before)) {
		i := e.items[g]
		if !after[g] && i.tpl != nil && rules.Items[i.tpl.ID].Stack {
			dst, err := e.stock.merge(i, mounted)
			if err != nil {
				return nil, nil, err
			}
			if dst != "" {
				e.touched[dst] = true
			}
		}
		e.touched[g] = true
	}
	maps.Copy(e.touched, after)
	all, err := e.s.backpackItems(e.tx, e.user)
	if err != nil {
		return nil, nil, err
	}
	index := packIndex(all)
	var removed []string
	for _, g := range slices.Sorted(maps.Keys(previous)) {
		i, ok := index[g]
		if !ok {
			removed = append(removed, g)
		} else if i.count != previous[g] {
			e.touched[g] = true
		}
	}
	for _, i := range all {
		if _, ok := previous[i.guid]; i.owned && !ok {
			e.touched[i.guid] = true
		}
	}
	delete(e.touched, rod.guid)
	ids := append(slices.Sorted(maps.Keys(e.touched)), rod.guid)
	parents := rigParents(e.rods)
	var elements [][]byte
	for _, g := range ids {
		i := index[g]
		if i.tpl == nil {
			continue
		}
		el, err := e.s.inventoryElement(e.tx, e.user, i, nil, true)
		if err != nil {
			return nil, nil, err
		}
		elements = append(elements, rigParentElement(el, i, parents[g], e.rods, true))
	}
	if len(removed) > 65535 || len(elements) > 65535 {
		return nil, nil, errors.New("本次钓组变更超出物品数量限制。")
	}
	push := itemsPush(elements)
	reply := append(object(800), 0)
	reply = append(reply, push.payload[:len(push.payload)-1]...)
	var pushes []serverPush
	if len(removed) > 0 {
		ids := le.AppendUint16([]byte{6}, uint16(len(removed)))
		for _, g := range removed {
			ids = append(ids, g...)
		}
		reply = append(reply, ids...)
		removal := append([]byte{3, 3, '5', '2', '4', 1, 0}, ids...)
		pushes = append(pushes, serverPush{4, 21, append(removal, 1)})
	} else {
		reply = append(reply, 0)
	}
	pushes = append(pushes, push)
	if len(reply) > 8<<20-18 {
		return nil, nil, errors.New("本次钓组更新过大。")
	}
	if err = e.tx.Commit(); err != nil {
		return nil, nil, err
	}
	return reply, pushes, nil
}
