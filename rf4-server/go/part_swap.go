package main

import (
	"database/sql"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math"
	"slices"
	"sort"
	"strings"
	"sync"

	"github.com/google/uuid"
)

//go:embed part_swap.json.gz
var partSwapData []byte

// Workshop part replacement (items.part_candidates, apply_part_overrides).
type partSlot struct {
	Name                                 string
	Class                                int
	Def, Kind, GUID, Cond, Cond2         int
	Ticks, Filetime, Brake, Speed, Power int
}
type partLayout struct {
	Strength, Def int
	Parts         map[string]partSlot
}

// partModel is one part definition: what it writes and what it costs.
type partModel struct {
	def, kind, class    int
	brake, speed, power *float64
	strength            *float64
	priceCents          int64
	customGold          *int64
	custom              bool
}

func (m *partModel) UnmarshalJSON(b []byte) error {
	return json.Unmarshal(b, &[]any{&m.def, &m.kind, &m.class, &m.brake, &m.speed, &m.power, &m.strength,
		&m.priceCents, &m.customGold, &m.custom})
}

type partAssets struct {
	Layouts  map[string]partLayout
	Defs     map[string]partModel
	Compat   map[string]map[string][]string
	Custom   map[string][]string
	Bom      map[string]map[string]string
	Variants map[string]map[string]int
	byIndex  []string // part models in definition order
}

var loadPartAssets = sync.OnceValues(func() (*partAssets, error) {
	a := &partAssets{}
	if err := decodeGzipJSON(partSwapData, a); err != nil {
		return nil, err
	}
	a.byIndex = sortedKeys(a.Defs)
	sort.SliceStable(a.byIndex, func(i, j int) bool { return a.Defs[a.byIndex[i]].def < a.Defs[a.byIndex[j]].def })
	return a, nil
})

const (
	partWorkCents  = 10000
	blankClass     = 36
	gearClass      = 52
	brakeClass     = 9
	engineClass    = 81
	kindFlagMask   = 0x400 | 0x800
	kindBrokenFlag = 0x80
	partListLimit  = 32
	filetimeEpoch  = 116444736000000000
)

func (a *partAssets) layoutOf(i packItem) (partLayout, bool) {
	if i.tpl == nil {
		return partLayout{}, false
	}
	if !i.owned {
		if l, ok := a.Layouts[hex.EncodeToString([]byte(i.guid))]; ok {
			return l, true
		}
	}
	l, ok := a.Layouts[i.tpl.ID]
	return l, ok
}

func familyPrefix(sid string) string {
	k := max(strings.LastIndex(sid, "-"), strings.LastIndex(sid, "_"))
	if k < 0 {
		return ""
	}
	return sid[:k+1]
}

// alternatives is items.part_alternatives: oils are universal, reel parts
// follow the compatibility table (or the installed part's model family),
// blanks list only the custom blanks; rings are repair-only.
func (a *partAssets) alternatives(host string, class int, installed string) []string {
	if class == 5 {
		return nil
	}
	seen := map[string]bool{}
	if installed != "" {
		seen[installed] = true
	}
	var out []string
	add := func(sid string) {
		if m, ok := a.Defs[sid]; ok && sid != "" && !seen[sid] && m.class == class {
			seen[sid] = true
			out = append(out, sid)
		}
	}
	tail := func() []string {
		var t []string
		for _, sid := range a.Custom[fmt.Sprint(class)] {
			if m, ok := a.Defs[sid]; ok && sid != "" && !seen[sid] && m.class == class {
				seen[sid] = true
				t = append(t, sid)
			}
		}
		return t
	}
	limit := func(s []string) []string { return s[:min(len(s), partListLimit)] }
	if class == 10 {
		for _, sid := range a.byIndex {
			add(sid)
		}
		return limit(out)
	}
	if class == blankClass {
		return tail()
	}
	if compat, ok := a.Compat[host]; ok {
		for _, sid := range compat[fmt.Sprint(class)] {
			add(sid)
		}
		return append(limit(out), tail()...)
	}
	prefix := familyPrefix(installed)
	if prefix == "" {
		return tail()
	}
	for _, sid := range a.byIndex {
		if strings.HasPrefix(sid, prefix) {
			add(sid)
		}
	}
	return append(limit(out), tail()...)
}

// candidates is items.part_candidates: the alternatives plus the factory
// part, so the client's "original" card can switch back.
func (a *partAssets) candidates(host string, class int, installed string) []string {
	alts := a.alternatives(host, class, installed)
	if def := a.Bom[host][fmt.Sprint(class)]; def != "" && !strings.EqualFold(def, installed) && !slices.Contains(alts, def) {
		alts = append(alts, def)
	}
	return alts
}

// swapPrice is the 507 line of a replacement: labour plus the part.
func (a *partAssets) swapPrice(sid string) (silver, gold int64, goldOK bool) {
	m := a.Defs[sid]
	silver = partWorkCents + m.priceCents
	if m.custom {
		if m.customGold != nil {
			return silver, max(0, *m.customGold), true
		}
		return silver, 0, false
	}
	return silver, (silver + 5000) / 10000, true
}

// partOverrides reads item_part_override: part key -> installed model.
func partOverrides(tx *sql.Tx, user int64, guid string) (map[string]string, error) {
	rows, err := tx.Query("SELECT part,system_id FROM item_part_override WHERE userid=? AND owner_guid=?", user, []byte(guid))
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]string{}
	for rows.Next() {
		var part, sid string
		if err = rows.Scan(&part, &sid); err != nil {
			return nil, err
		}
		out[part] = sid
	}
	return out, rows.Err()
}

// applyPartOverrides is items.apply_part_overrides on a fresh template
// element: each replaced part gets its model's definition, kind, drag or
// engine values, a derived GUID, full condition and new timestamps; a gear
// or blank also sets the root strength, a custom blank the rod's variant.
func applyPartOverrides(i packItem, b []byte, overrides map[string]string) error {
	if len(overrides) == 0 {
		return nil
	}
	a, err := loadPartAssets()
	if err != nil {
		return err
	}
	layout, ok := a.layoutOf(i)
	if !ok {
		return nil
	}
	put32 := func(off int, v uint32) {
		if off >= 0 {
			le.PutUint32(b[off:], v)
		}
	}
	putF := func(off int, v float64) { put32(off, math.Float32bits(float32(v))) }
	for _, part := range sortedKeys(overrides) {
		sid := overrides[part]
		slot, ok := layout.Parts[part]
		m, known := a.Defs[sid]
		if !ok || !known || sid == "" || slot.Class != m.class {
			continue
		}
		put32(slot.Def, uint32(int32(m.def)))
		if slot.Kind >= 0 {
			sample := int32(le.Uint32(b[slot.Kind:]))
			put32(slot.Kind, uint32(int32(m.kind)&^(kindFlagMask|kindBrokenFlag)|sample&kindFlagMask))
		}
		switch {
		case m.class == brakeClass && m.brake != nil:
			putF(slot.Brake, *m.brake)
		case m.class == engineClass && m.speed != nil && *m.speed != 0:
			putF(slot.Speed, *m.speed)
			putF(slot.Power, *m.power)
		}
		if (m.class == gearClass || m.class == blankClass) && m.strength != nil && *m.strength != 0 {
			putF(layout.Strength, *m.strength)
		}
		if m.class == blankClass {
			// The detail page reads a rod's strength from its definition:
			// a custom blank points the rod at its rod x blank variant.
			if v, ok := a.Variants[i.tpl.ID][sid]; ok {
				put32(layout.Def, uint32(int32(v)))
			}
		}
		g := uuid.NewSHA1(uuid.NameSpaceOID, []byte(fmt.Sprintf("%x/partoverride/%s/%s", i.guid, slot.Name, sid)))
		copy(b[slot.GUID:], g[:])
		putF(slot.Cond, 1)
		putF(slot.Cond2, 1)
		if slot.Ticks >= 0 {
			le.PutUint64(b[slot.Ticks:], fishRevision())
		}
		if slot.Filetime >= 0 {
			le.PutUint64(b[slot.Filetime:], uint64(filetimeEpoch+stateNow().UnixNano()/100))
		}
	}
	return nil
}

// replaceParts applies the saved replacements of a rod or reel and then the
// order's pending ones (the 21/3 preview).
func replaceParts(tx *sql.Tx, user int64, i packItem, b []byte, pending map[string]string) error {
	a, err := loadPartAssets()
	if err != nil {
		return err
	}
	if _, ok := a.layoutOf(i); !ok {
		return nil
	}
	saved, err := partOverrides(tx, user, i.guid)
	if err != nil {
		return err
	}
	for part, sid := range pending {
		saved[part] = sid
	}
	return applyPartOverrides(i, b, saved)
}

// overrideStrength is a replaced gear's or blank's strength, which
// carries the rig's breaking point.
func overrideStrength(tx *sql.Tx, user int64, guid, part string) (float64, bool) {
	var sid string
	if tx.QueryRow("SELECT system_id FROM item_part_override WHERE userid=? AND owner_guid=? AND part=?", user, []byte(guid), part).Scan(&sid) != nil {
		return 0, false
	}
	a, err := loadPartAssets()
	if err != nil {
		return 0, false
	}
	if m, ok := a.Defs[sid]; ok && m.strength != nil && *m.strength > 0 {
		return *m.strength, true
	}
	return 0, false
}
