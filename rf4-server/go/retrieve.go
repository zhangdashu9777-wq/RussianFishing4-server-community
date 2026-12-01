package main

import (
	"database/sql"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
)

type rodLayout struct{ Line, Reel, Rig, Name, Components, Tip [2]int }

type savedComponent struct {
	class byte
	guid  [16]byte
	slot  int32
}

// Older saves may encode the class and slot as decimal strings.
func rigInteger(raw json.RawMessage, bits int) (int64, error) {
	value := string(raw)
	if len(raw) > 0 && raw[0] == '"' {
		if err := json.Unmarshal(raw, &value); err != nil {
			return 0, err
		}
	}
	return strconv.ParseInt(strings.TrimSpace(value), 10, bits)
}

func savedComponents(raw string) ([]savedComponent, error) {
	var rows [][]json.RawMessage
	if err := json.Unmarshal([]byte(raw), &rows); err != nil {
		return nil, err
	}
	if len(rows) > math.MaxUint16 {
		return nil, errors.New("钓组配件数量超出范围。")
	}
	out := make([]savedComponent, 0, len(rows))
	for _, r := range rows {
		var c savedComponent
		var id string
		if len(r) != 3 || json.Unmarshal(r[1], &id) != nil {
			continue
		}
		class, classErr := rigInteger(r[0], 32)
		slot, slotErr := rigInteger(r[2], 32)
		if classErr != nil || class < 0 || class > 255 || slotErr != nil {
			continue
		}
		c.class, c.slot = byte(class), int32(slot)
		// Empty slots are encoded with a 16-byte zero GUID in native rods.
		g, err := decodeRodGUID(id)
		if err != nil {
			return nil, err
		}
		c.guid = g
		out = append(out, c)
	}
	sort.SliceStable(out, func(i, j int) bool { return out[i].slot < out[j].slot })
	return out, nil
}

func decodeRodGUID(s string) ([16]byte, error) {
	var id [16]byte
	b, err := hex.DecodeString(s)
	if err != nil || len(b) != 16 {
		return id, errors.New("钓组配件标识无效。")
	}
	copy(id[:], b)
	return id, nil
}

func rodLink(value json.RawMessage, fallback []byte) ([]byte, error) {
	if value == nil {
		return fallback, nil
	}
	var id *string
	if err := json.Unmarshal(value, &id); err != nil {
		return nil, err
	}
	if id == nil {
		return []byte{0}, nil
	}
	guid, err := decodeRodGUID(*id)
	if err != nil {
		return nil, err
	}
	return append([]byte{1}, guid[:]...), nil
}

//go:embed touch_ticks.json.gz
var touchTickData []byte

var loadTouchTicks = sync.OnceValues(func() (map[string][]int, error) {
	var a map[string][]int
	err := decodeGzipJSON(touchTickData, &a)
	return a, err
})

// touchNested is the nested half of items.touch_element_deep: the client
// replaces a rod's blank or a reel's gear only when the part's own
// modification ticks advance, so a touched element bumps them all.
func touchNested(i packItem, b []byte) error {
	all, err := loadTouchTicks()
	if err != nil {
		return err
	}
	offsets, ok := all[i.tpl.ID]
	if !i.owned {
		if starter, found := all[hex.EncodeToString([]byte(i.guid))]; found {
			offsets, ok = starter, true
		}
	}
	if !ok {
		return nil
	}
	rev := fishRevision()
	for _, off := range offsets {
		if off > i.tpl.Parent {
			off += len(b) - len(i.tpl.Raw) // an equipped item's parent GUID
		}
		le.PutUint64(b[off:], rev)
	}
	return nil
}

func (s *service) inventoryElement(tx *sql.Tx, user int64, i packItem, equipped map[int]string, touch bool) ([]byte, error) {
	return s.renderElement(tx, user, i, equipped, touch, nil, nil)
}

// renderElement is inventoryElement with the repaired parts shown as new
// and the pending part replacements installed (the workshop's 21/3 preview).
func (s *service) renderElement(tx *sql.Tx, user int64, i packItem, equipped map[int]string, touch bool, repaired map[string]bool, swaps map[string]string) ([]byte, error) {
	b, err := i.element(equipped, s.catalog.backpack.Body)
	if err == nil && i.owned && !i.flat {
		// _finish_element writes the nominal strength first (a 803 receipt does not).
		err = applyStrength(i, b)
	}
	if err == nil {
		err = replaceParts(tx, user, i, b, swaps)
	}
	if err == nil {
		err = s.renderTicket(tx, user, i, b)
	}
	if err == nil {
		err = injectWear(tx, user, i, b, repaired)
	}
	if err == nil && len(swaps) > 0 {
		// A previewed replacement is new, whatever the old part's wear.
		err = applyPartOverrides(i, b, swaps)
	}
	if err == nil {
		err = applyFavorite(tx, user, i.guid, b)
	}
	if err == nil && touch {
		err = touchNested(i, b)
	}
	if err == nil && i.tpl.Rod == nil {
		b, err = applyLureHooks(tx, user, i, b, touch)
	}
	if err == nil && i.tpl.Rod == nil {
		b, err = s.applyCraftMeta(tx, user, i, b)
	}
	if err != nil || i.tpl.Rod == nil {
		return b, err
	}
	if touch {
		le.PutUint64(b[i.tpl.Modified:], fishRevision())
	}
	var kind byte
	var name sql.NullString
	var raw, extra string
	err = tx.QueryRow("SELECT rig_type,rig_name,comps,extra FROM rod_rigs WHERE userid=? AND rod_guid=?", user, []byte(i.guid)).Scan(&kind, &name, &raw, &extra)
	if err == sql.ErrNoRows {
		return b, nil
	}
	if err != nil {
		return nil, err
	}
	var parts struct {
		Reel, Line json.RawMessage
		Mount      int32
		Settings   map[string]int32
		Tip        string
	}
	if err = json.Unmarshal([]byte(extra), &parts); err != nil {
		return nil, err
	}
	comps, err := savedComponents(raw)
	if err != nil {
		return nil, err
	}
	l := i.tpl.Rod
	line, err := rodLink(parts.Line, b[l.Line[0]:l.Line[1]])
	if err != nil {
		return nil, err
	}
	reel, err := rodLink(parts.Reel, b[l.Reel[0]:l.Reel[1]])
	if err != nil {
		return nil, err
	}
	out := append(slices.Clone(b[:l.Line[0]]), line...)
	out = append(out, reel...)
	out = append(out, b[l.Rig[0]:l.Name[0]]...)
	if name.String == "" {
		out = append(out, b[l.Name[0]:l.Name[1]]...)
	} else {
		if len(name.String) > 254 {
			return nil, errors.New("钓组名称过长。")
		}
		out = append(out, byte(len(name.String)))
		out = append(out, name.String...)
	}
	out = append(out, kind, 3, 2, '8', '1')
	out = le.AppendUint16(out, uint16(len(comps)))
	for _, c := range comps {
		out = append(out, object(152)...)
		out = append(out, c.class)
		out = append(out, c.guid[:]...)
		out = le.AppendUint32(out, uint32(c.slot))
	}
	settings := slices.Clone(b[l.Components[1]:l.Rig[1]])
	for n, k := range []string{"cjdcmkigbce", "emcfgollbac", "cneblbfjidi", "mbkplnbfajf"} {
		if v, ok := parts.Settings[k]; ok {
			le.PutUint32(settings[4+n*4:], uint32(v))
		}
	}
	if m, ok := s.catalog.backpack.Mounts[int(kind)]; ok {
		if parts.Mount <= 0 || parts.Mount&m.Mask != parts.Mount {
			parts.Mount = m.Default
		}
		le.PutUint32(settings[20:], uint32(parts.Mount))
		le.PutUint32(settings[24:], uint32(m.Mask))
	}
	out = append(out, settings...)
	if parts.Tip == "" {
		return append(out, b[l.Rig[1]:]...), nil
	}
	out = append(out, b[l.Rig[1]:l.Tip[0]]...)
	out = append(out, sized([]byte(parts.Tip))...)
	return append(out, b[l.Tip[1]:]...), nil
}

// The reel-complete packet only refreshes the account's held rod. A pending
// fish from an earlier landing must never be awarded by retrieving an empty rig.
func (s *service) emptyRetrieve(user int64) ([]byte, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	reader := castReader{tx, user, &s.catalog.cast, s.accounts.classes}
	rod, err := reader.fallbackRod()
	if err != nil {
		return nil, err
	}
	b := slices.Clone(s.catalog.backpack.ReelPrefix)
	if len(rod) != 0 {
		items, err := s.backpackItems(tx, user)
		if err != nil {
			return nil, err
		}
		for _, i := range items {
			if i.guid != string(rod) {
				continue
			}
			if i.tpl == nil {
				return nil, errors.New("这根鱼竿的存档详情尚未迁移。")
			}
			if i.tpl.Rod == nil {
				break
			}
			element, err := s.inventoryElement(tx, user, i, nil, true)
			if err != nil {
				return nil, err
			}
			b = le.AppendUint16(b, 1)
			return append(append(b, element...), 0), tx.Commit()
		}
	}
	return append(b, 0, 0, 0), nil
}
