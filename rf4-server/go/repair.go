package main

import (
	"bytes"
	"database/sql"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"slices"
	"strings"
	"sync"
	"unicode/utf8"
)

//go:embed repair_parts.json.gz
var repairPartData []byte

// repairRow is one wear.repair_parts entry of a rod or reel template:
// the part key, its nested GUID's offset and the installed systemId.
type repairRow struct {
	part string
	guid int
	sid  string
}

func (r *repairRow) UnmarshalJSON(b []byte) error {
	return json.Unmarshal(b, &[]any{&r.part, &r.guid, &r.sid})
}

var loadRepairParts = sync.OnceValues(func() (map[string][]repairRow, error) {
	var a map[string][]repairRow
	err := decodeGzipJSON(repairPartData, &a)
	return a, err
})

const (
	repairWorkCents = 10000 // labour per repaired part
	repairPartHours = 2     // 507's minimum work time
)

// repairGold is handlers.repair_gold: 100 silver is one gold, rounded.
func repairGold(cents int64) int64 {
	if cents <= 0 {
		return 0
	}
	return max(1, int64(math.RoundToEven(float64(cents)/10000)))
}

// repairPrice is handlers.repair_price with the labour fee: a part worn
// by at most 0.05% is free.
func repairPrice(cond float64) int64 {
	loss := max(0, 1-cond)
	if loss <= 0.0005 {
		return 0
	}
	return repairWorkCents + int64(loss*repairWorkCents)
}

func repairLevel(v float64) int32 {
	switch {
	case v >= 0.99999:
		return 5
	case v >= 0.9:
		return 4
	case v >= 0.5:
		return 3
	case v >= 0.1:
		return 2
	}
	return 1
}

type repairPart struct {
	part, sid string
	guid      []byte
	cond      float64
}

// repairParts is wear.repair_parts on the item's current element: every
// nested part with the condition the client sees.
func (s *service) repairParts(tx *sql.Tx, user int64, i packItem) ([]repairPart, error) {
	all, err := loadRepairParts()
	if err != nil || i.tpl == nil {
		return nil, err
	}
	rows, ok := all[i.tpl.ID]
	if !i.owned {
		if starter, found := all[hex.EncodeToString([]byte(i.guid))]; found {
			rows, ok = starter, true
		}
	}
	if !ok {
		return nil, nil
	}
	assets, err := loadRigAssets()
	if err != nil {
		return nil, err
	}
	b, err := i.element(nil, s.catalog.backpack.Body)
	if err != nil {
		return nil, err
	}
	if err = replaceParts(tx, user, i, b, nil); err != nil {
		return nil, err
	}
	saved, err := partOverrides(tx, user, i.guid)
	if err != nil {
		return nil, err
	}
	if err = injectWear(tx, user, i, b, nil); err != nil {
		return nil, err
	}
	conds := map[string]int{}
	if w, ok := assets.wearOf(i); ok {
		for _, p := range w.Parts {
			var part string
			at := -1
			if json.Unmarshal(p[0], &part) == nil && json.Unmarshal(p[1], &at) == nil {
				conds[part] = at
			}
		}
	}
	var out []repairPart
	for _, r := range rows {
		p := repairPart{part: r.part, sid: r.sid, guid: bytes.Clone(b[r.guid : r.guid+16]), cond: 1}
		if sid, ok := saved[r.part]; ok && sid != "" {
			p.sid = sid
		}
		if at, ok := conds[r.part]; ok && at >= 0 {
			p.cond = max(0, min(1, float64(math.Float32frombits(le.Uint32(b[at:])))))
		}
		out = append(out, p)
	}
	return out, nil
}

func repairableClass(c int) bool { return c == 3 || c == 6 }

// ownerCondition is wear.owner_condition: the worst recorded part.
func ownerCondition(tx *sql.Tx, user int64, guid string) (float64, error) {
	rows, err := tx.Query("SELECT part FROM item_wear WHERE userid=? AND owner_guid=?", user, []byte(guid))
	if err != nil {
		return 0, err
	}
	var parts []string
	for rows.Next() {
		var p string
		if err = rows.Scan(&p); err != nil {
			rows.Close()
			return 0, err
		}
		parts = append(parts, p)
	}
	rows.Close()
	worst := 1.0
	for _, p := range parts {
		v, _, err := partCondition(tx, user, guid, p)
		if err != nil {
			return 0, err
		}
		worst = min(worst, v)
	}
	return worst, nil
}

// repairList handles 21/1: the condition of every rod and reel in the
// backpack, which the client matches by GUID to its own workshop list.
func (s *service) repairList(user int64) ([]byte, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	items, err := s.backpackItems(tx, user)
	if err != nil {
		return nil, err
	}
	var body []byte
	n := 0
	seen := map[string]bool{}
	for _, i := range items {
		if seen[i.guid] || i.tpl == nil || !repairableClass(s.accounts.classes[i.tpl.ID]) {
			continue
		}
		seen[i.guid] = true
		cond, err := ownerCondition(tx, user, i.guid)
		if err != nil {
			return nil, err
		}
		el := le.AppendUint32(append(object(505), i.guid...), math.Float32bits(float32(cond)))
		body = append(append(body, le.AppendUint32(el, uint32(repairLevel(cond)))...), 7, 3, '2', '9', '3', 0, 0)
		n++
	}
	out := le.AppendUint16([]byte{3, 3, '1', '4', '4'}, uint16(n))
	return append(out, body...), tx.Commit()
}

// repairDetail handles 21/2: each part of one item with its repair quote.
// A broken blank retires the whole rod; a blank is never repaired but can be
// replaced. The installed part comes first, then the replacement models.
func (s *service) repairDetail(user int64, args []byte) ([]byte, error) {
	var guid []byte
	for _, v := range typedArgs(args) {
		if g, ok := v.([]byte); ok && len(g) == 16 {
			guid = g
		}
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	var parts []repairPart
	retired := false
	host := ""
	if guid != nil {
		items, err := s.backpackItems(tx, user)
		if err != nil {
			return nil, err
		}
		if i, ok := packIndex(items)[string(guid)]; ok {
			if i.tpl != nil {
				host = i.tpl.ID
			}
			if parts, err = s.repairParts(tx, user, i); err != nil {
				return nil, err
			}
			if retired, err = blankBroken(tx, user, i.guid, parts); err != nil {
				return nil, err
			}
		}
	}
	out := append(object(503), guid...)
	if guid == nil {
		out = append(out, make([]byte, 16)...)
	}
	out = le.AppendUint16(append(out, 3, 3, '1', '4', '3'), uint16(len(parts)))
	for _, p := range parts {
		blocked := p.part == "rod.blank" || retired
		var silver int64
		if !blocked {
			silver = repairPrice(p.cond)
		}
		var choices [][]byte
		if p.sid != "" && !blocked {
			// The installed part comes first; a free repair still shows one
			// cent, or the client reads the row as out of stock.
			shown := max(silver, 1)
			work := int64(0)
			if silver > 0 {
				work = repairWorkCents
			}
			choices = append(choices, repairChoice(p.sid, work, shown, repairGold(shown)))
		}
		if class, ok := s.accounts.classes[p.sid]; ok && p.sid != "" && !retired {
			// The other entries are replacement models ("N variants").
			models, err := loadPartAssets()
			if err != nil {
				return nil, err
			}
			for _, alt := range models.candidates(host, class, p.sid) {
				silver, gold, _ := models.swapPrice(alt)
				choices = append(choices, repairChoice(alt, partWorkCents, silver, gold))
			}
		}
		el := le.AppendUint32(append(object(504), p.guid...), math.Float32bits(float32(p.cond)))
		el = le.AppendUint32(el, uint32(repairLevel(p.cond)))
		el = append(el, object(17497)...)
		el = append(el, make([]byte, 16)...)
		if retired {
			el = append(el, 1)
		} else {
			el = append(el, 0)
		}
		el = le.AppendUint16(append(el, 3, 3, '1', '4', '6'), uint16(len(choices)))
		for _, c := range choices {
			el = append(el, c...)
		}
		out = append(out, el...)
	}
	return out, tx.Commit()
}

// repairChoice is items.repair_replace_element: labour and the total.
func repairChoice(sid string, work, silver, gold int64) []byte {
	b := append(append(object(507), byte(len(sid))), sid...)
	b = le.AppendUint64(append(b, object(17497)...), uint64(work))
	b = le.AppendUint64(b, 0)
	b = le.AppendUint64(append(b, object(17497)...), uint64(silver))
	b = le.AppendUint64(b, uint64(gold))
	return le.AppendUint32(b, repairPartHours)
}

func blankBroken(tx *sql.Tx, user int64, guid string, parts []repairPart) (bool, error) {
	for _, p := range parts {
		if p.part == "rod.blank" {
			_, broken, err := partCondition(tx, user, guid, "rod.blank")
			return broken, err
		}
	}
	return false, nil
}

// typedArgs is handlers.parse_typed_args.
func typedArgs(b []byte) []any {
	if len(b) < 2 {
		return nil
	}
	var out []any
	pos := 2
	for range int(b[0]) {
		if pos >= len(b) {
			break
		}
		marker := b[pos]
		pos++
		switch marker {
		case 0x0c:
			if pos+16 > len(b) {
				return out
			}
			out = append(out, b[pos:pos+16])
			pos += 16
		case 0x0d, 0x10, 0x13:
			if pos+4 > len(b) {
				return out
			}
			out = append(out, int32(le.Uint32(b[pos:])))
			pos += 4
		case 0x11:
			if pos+8 > len(b) {
				return out
			}
			out = append(out, int64(le.Uint64(b[pos:])))
			pos += 8
		case 0x14:
			if pos >= len(b) || pos+1+int(b[pos]) > len(b) {
				return nil
			}
			out = append(out, string(b[pos+1:pos+1+int(b[pos])]))
			pos += 1 + int(b[pos])
		case 0x0e:
			out = append(out, true)
		case 0x0f:
			out = append(out, false)
		case 0x00:
			out = append(out, nil)
		default:
			return out
		}
	}
	return out
}

type repairOrder struct {
	item    []byte
	rows    []repairOrderRow
	useGold bool
	amount  int64
}

type repairOrderRow struct {
	class byte
	sid   string
}

var errBadOrder = errors.New("维修订单格式无效，请重新打开维修站。")

// parseRepairOrder is repair_protocol.parse_order (DTO17510).
func parseRepairOrder(b []byte) (repairOrder, error) {
	var o repairOrder
	pos := 0
	take := func(n int) []byte {
		if pos+n > len(b) {
			pos = len(b) + 1
			return nil
		}
		pos += n
		return b[pos-n : pos]
	}
	str := func() (string, bool) {
		n := take(1)
		if n == nil {
			return "", false
		}
		if n[0] == 0xff {
			return "", true
		}
		v := take(int(n[0]))
		return string(v), v != nil && utf8.Valid(v)
	}
	boolean := func() (bool, bool) {
		v := take(1)
		return v != nil && v[0] == 1, v != nil && v[0] <= 1
	}
	if !bytes.Equal(take(3), []byte{2, 0, 0x14}) {
		return o, errBadOrder
	}
	if _, ok := str(); !ok || !bytes.Equal(take(5), object(17510)) {
		return o, errBadOrder
	}
	o.item = take(16)
	mark := take(1)
	switch {
	case mark == nil:
		return o, errBadOrder
	case mark[0] == 3:
		if !bytes.Equal(take(4), []byte{3, '5', '0', '3'}) {
			return o, errBadOrder
		}
		n := take(2)
		if n == nil {
			return o, errBadOrder
		}
		for range le.Uint16(n) {
			c := take(6)
			if c == nil || !bytes.Equal(c[:5], object(17509)) {
				return o, errBadOrder
			}
			sid, ok := str()
			if !ok {
				return o, errBadOrder
			}
			o.rows = append(o.rows, repairOrderRow{c[5], sid})
		}
	case mark[0] != 0:
		return o, errBadOrder
	}
	var ok bool
	if o.useGold, ok = boolean(); !ok {
		return o, errBadOrder
	}
	amount := take(8)
	if amount == nil {
		return o, errBadOrder
	}
	o.amount = int64(le.Uint64(amount))
	if pos < len(b) {
		if _, ok = boolean(); !ok {
			return o, errBadOrder
		}
	}
	if pos != len(b) {
		return o, errBadOrder
	}
	return o, nil
}

// repairSelection is handlers._repair_selection: rows naming the installed
// model repair it, rows naming another listed model replace it.
func (s *service) repairSelection(tx *sql.Tx, user int64, args []byte) (repairOrder, packItem, []repairPart, []partSwap, error) {
	o, err := parseRepairOrder(args)
	if err != nil {
		return o, packItem{}, nil, nil, err
	}
	items, err := s.backpackItems(tx, user)
	if err != nil {
		return o, packItem{}, nil, nil, err
	}
	i, ok := packIndex(items)[string(o.item)]
	if !ok || i.tpl == nil || !repairableClass(s.accounts.classes[i.tpl.ID]) {
		return o, i, nil, nil, errors.New("该装备不存在或不属于当前账号。")
	}
	parts, err := s.repairParts(tx, user, i)
	if err != nil {
		return o, i, nil, nil, err
	}
	if broken, err := blankBroken(tx, user, i.guid, parts); err != nil || broken {
		if err == nil {
			err = errors.New("鱼竿已折断，无法维修或更换零件。")
		}
		return o, i, nil, nil, err
	}
	byClass := map[int]repairPart{}
	for _, p := range parts {
		if c, ok := s.accounts.classes[p.sid]; ok && p.sid != "" {
			if _, seen := byClass[c]; !seen {
				byClass[c] = p
			}
		}
	}
	var repairs []repairPart
	var swaps []partSwap
	seen, swapped := map[string]bool{}, map[string]bool{}
	for _, row := range o.rows {
		p, ok := byClass[int(row.class)]
		if !ok {
			return o, i, nil, nil, errors.New("维修零件与当前装备不匹配，请重新选择。")
		}
		if row.sid == "" || strings.EqualFold(row.sid, p.sid) {
			// The installed model (or none) is a repair; a blank is only replaced.
			if p.part == "rod.blank" {
				return o, i, nil, nil, errors.New("杆胚不允许维修，只能更换。")
			}
			if swapped[p.part] {
				return o, i, nil, nil, errors.New("同一零件不能同时维修和更换。")
			}
			if !seen[p.part] {
				repairs = append(repairs, p)
				seen[p.part] = true
			}
			continue
		}
		if class, ok := s.accounts.classes[row.sid]; !ok || class != int(row.class) {
			return o, i, nil, nil, errors.New("该零件没有可用的替代型号，请重新选择。")
		}
		// The same candidates as 21/2, including the factory part.
		models, err := loadPartAssets()
		if err != nil {
			return o, i, nil, nil, err
		}
		if !slices.Contains(models.candidates(i.tpl.ID, int(row.class), p.sid), row.sid) {
			return o, i, nil, nil, errors.New("该替代零件与当前装备不匹配，请重新选择。")
		}
		if seen[p.part] {
			return o, i, nil, nil, errors.New("同一零件不能同时维修和更换。")
		}
		if !swapped[p.part] {
			swaps = append(swaps, partSwap{p, row.sid})
			swapped[p.part] = true
		}
	}
	return o, i, repairs, swaps, nil
}

type partSwap struct {
	part repairPart
	sid  string
}

// parentedElement is _element_for_guid: the item with its rig parent.
func (s *service) parentedElement(tx *sql.Tx, user int64, i packItem, touch bool, repaired map[string]bool, swaps map[string]string) ([]byte, error) {
	el, err := s.renderElement(tx, user, i, nil, touch, repaired, swaps)
	if err != nil {
		return nil, err
	}
	rods, err := savedRods(tx, user, false)
	if err != nil {
		return nil, err
	}
	return rigParentElement(el, i, rigParents(rods)[i.guid], rods, touch), nil
}

// repairPreview handles 21/3: the item as it would be after the selected
// repairs and replacements, without payment or saved changes.
func (s *service) repairPreview(user int64, args []byte) ([]byte, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	_, i, repairs, swaps, err := s.repairSelection(tx, user, args)
	if err != nil {
		return nil, err
	}
	repaired := map[string]bool{}
	for _, p := range repairs {
		repaired[p.part] = true
	}
	return s.parentedElement(tx, user, i, false, repaired, swapMap(swaps))
}

func swapMap(swaps []partSwap) map[string]string {
	if len(swaps) == 0 {
		return nil
	}
	out := map[string]string{}
	for _, sw := range swaps {
		out[sw.part.part] = sw.sid
	}
	return out
}

// repairSubmit handles 21/4: the quoted total in silver or gold pays for the
// selected repairs. A stale quote is refused; a replay with nothing left to
// repair returns the item free of charge.
func (s *service) repairSubmit(user int64, args []byte) ([]byte, []serverPush, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	o, i, repairs, swaps, err := s.repairSelection(tx, user, args)
	if err != nil {
		return nil, nil, err
	}
	if len(repairs) == 0 && len(swaps) == 0 {
		return nil, nil, errors.New("请先选择需要维修或更换的零件。")
	}
	if o.amount < 0 {
		return nil, nil, errors.New("维修报价无效，请重新选择零件后再支付。")
	}
	var picked []string
	var shownTotal, chargeTotal, shownGold, chargeGold int64
	for _, p := range repairs {
		price := repairPrice(p.cond)
		shown := max(price, 1)
		shownTotal += shown
		shownGold += repairGold(shown)
		if price > 0 {
			picked = append(picked, p.part)
			chargeTotal += price
			chargeGold += repairGold(price)
		}
	}
	if len(swaps) > 0 {
		models, err := loadPartAssets()
		if err != nil {
			return nil, nil, err
		}
		for _, sw := range swaps {
			silver, gold, goldOK := models.swapPrice(sw.sid)
			if o.useGold && !goldOK {
				return nil, nil, errors.New("所选零件仅支持银币购买，请改用银币支付。")
			}
			shownTotal += silver
			chargeTotal += silver
			shownGold += gold
			chargeGold += gold
		}
	}
	var pushes []serverPush
	if chargeTotal > 0 {
		quoted := shownTotal
		if o.useGold {
			quoted = shownGold
		}
		if o.amount != quoted && !(o.useGold && o.amount == repairGold(shownTotal)) {
			return nil, nil, errors.New("维修报价已变化，请重新选择零件后再支付。")
		}
		column, amount, short := "money", chargeTotal, "银币不足，无法维修。"
		if o.useGold {
			column, amount, short = "gold", chargeGold, "金币不足，无法维修。"
		}
		res, err := tx.Exec("UPDATE accounts SET "+column+"="+column+"-? WHERE userid=? AND "+column+">=?", amount, user, amount)
		if err != nil {
			return nil, nil, err
		}
		if n, _ := res.RowsAffected(); n != 1 {
			return nil, nil, errors.New(short)
		}
		now := stateNow().Unix()
		for _, sw := range swaps {
			picked = append(picked, sw.part.part) // a new part starts unworn
		}
		for _, part := range picked {
			if _, err = tx.Exec(`INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,?,?,0,0,?)
                ON CONFLICT(userid,owner_guid,part) DO UPDATE SET used=0,broken=0,at=excluded.at`, user, []byte(i.guid), part, now); err != nil {
				return nil, nil, err
			}
		}
		for _, sw := range swaps {
			if _, err = tx.Exec(`INSERT INTO item_part_override(userid,owner_guid,part,system_id,at) VALUES(?,?,?,?,?)
                ON CONFLICT(userid,owner_guid,part) DO UPDATE SET system_id=excluded.system_id,at=excluded.at`, user, []byte(i.guid), sw.part.part, sw.sid, now); err != nil {
				return nil, nil, err
			}
		}
		var money, gold int64
		if err = tx.QueryRow("SELECT money,gold FROM accounts WHERE userid=?", user).Scan(&money, &gold); err != nil {
			return nil, nil, err
		}
		pushes = append(pushes, walletPush(money, gold))
	}
	fixed, err := s.parentedElement(tx, user, i, true, nil, nil)
	if err != nil {
		return nil, nil, err
	}
	if chargeTotal > 0 {
		pushes = append(pushes, itemsPush([][]byte{fixed}))
	}
	return fixed, pushes, tx.Commit()
}
