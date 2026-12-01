package main

import (
	"bytes"
	"database/sql"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/google/uuid"
	"math"
	"slices"
	"sync"
)

// What a crafted item carries into its element (items.build_element): the
// maker's name, a mix's ingredients and mass, a PVA bag's pellet and a
// leader's strength. Offsets are into the factory template.

// craftSchema is inventory's per-item metadata that crafting records.
const craftSchema = `CREATE TABLE IF NOT EXISTS item_parts(userid INTEGER NOT NULL,guid BLOB NOT NULL,parts TEXT NOT NULL,PRIMARY KEY(userid,guid));
    CREATE TABLE IF NOT EXISTS item_strength(userid INTEGER NOT NULL,guid BLOB NOT NULL,kg REAL NOT NULL,PRIMARY KEY(userid,guid));
    CREATE TABLE IF NOT EXISTS item_maker(userid INTEGER NOT NULL,guid BLOB NOT NULL,name TEXT NOT NULL,PRIMARY KEY(userid,guid));
    CREATE TABLE IF NOT EXISTS item_leader_mat(userid INTEGER NOT NULL,guid BLOB NOT NULL,mats TEXT NOT NULL,PRIMARY KEY(userid,guid));`

//go:embed craft_render.json.gz
var craftRenderData []byte

// strength_patches.json.gz is what items.apply_strength changes in each
// factory template: the nominal breaking strength and reel parameters.
//
//go:embed strength_patches.json.gz
var strengthPatchData []byte

var loadStrengthPatches = sync.OnceValues(func() (map[string][][2]any, error) {
	var p map[string][][2]any
	return p, decodeGzipJSON(strengthPatchData, &p)
})

func applyStrength(i packItem, b []byte) error {
	if i.tpl == nil || len(b) != len(i.tpl.Raw) {
		return nil
	}
	patches, err := loadStrengthPatches()
	if err != nil {
		return err
	}
	for _, p := range patches[i.tpl.ID] {
		at := int(p[0].(float64))
		v, err := hex.DecodeString(p[1].(string))
		if err != nil || at+len(v) > len(b) {
			return errors.New("invalid strength patch")
		}
		copy(b[at:], v)
	}
	return nil
}

type feedLayout struct {
	Base, Adds, Aroma, Mass, Count []int
}

type craftLayout struct {
	Maker []int
	Feed  *feedLayout
	Stick *struct {
		Mass, Span []int
		Inner      feedLayout
		// The mix a 803 receipt builds from another sample.
		Flat *struct {
			Raw   []byte
			Inner feedLayout
			Parts map[string][]int
		}
	}
	Pellet   []int
	Strength []int
	Slots    map[int][]int // a leader's line, braid and swivel by class
	// Bait made from a keepnet fish keeps the fish's length and weight.
	Baitfish *struct{ Length, Weight []int }
	// Taxidermy nests the keepnet fish and carries the plaque's name.
	Specimen *struct{ Fish, Name []int }
}

// leaderMat is a material's element nested in a crafted leader.
type leaderMat struct {
	Cls                            int
	Raw                            []byte
	GUID, Count, Created, Modified int
	Parts                          map[string][]int
}

type craftProduct struct {
	Cls       int
	Stackable bool
}

type craftAssets struct {
	Render   map[string]craftLayout
	Products map[string]craftProduct
	Kg       map[string]float64
	Mats     map[string]leaderMat
	// Taxidermy templates, which the shop factory lacks.
	Specimens map[string]*backpackTemplate
}

// specimenFish is the keepnet row a specimen keeps (specimens.craft).
func specimenFish(v map[string]any) (keepnetFish, error) {
	var f keepnetFish
	g, err := hex.DecodeString(fmt.Sprint(v["guid"]))
	if err != nil || len(g) != 16 {
		return f, errors.New("标本鱼获记录无效。")
	}
	str := func(k string) string { s, _ := v[k].(string); return s }
	num := func(k string) float64 { n, _ := v[k].(float64); return n }
	f.guid, f.species, f.place, f.bait, f.resident = g, str("system_id"), str("place"), str("bait"), str("namedfish_id")
	f.weight, f.length, f.size, f.caught = int32(num("weight_g")), num("length_m"), int(num("fish_size")), num("caught_at")
	if r, ok := v["rarity"].(float64); ok {
		f.rarity = sql.NullInt64{Int64: int64(r), Valid: true}
	}
	return f, nil
}

// leaderSlots is items._apply_leader_mats for a crafted leader: every slot
// cleared, then each recorded material nested under a GUID derived from the
// leader's.
func leaderSlots(tx *sql.Tx, user int64, i packItem, l craftLayout, a craftAssets) ([]byteEdit, error) {
	var raw string
	err := tx.QueryRow("SELECT mats FROM item_leader_mat WHERE userid=? AND guid=?", user, []byte(i.guid)).Scan(&raw)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var mats []struct {
		Item  string
		Count float64
	}
	if json.Unmarshal([]byte(raw), &mats) != nil || len(mats) == 0 {
		return nil, nil
	}
	names := map[int]string{11: "baadhdmaonp", 15: "mbnambppbom", 14: "lbadjgllglo"}
	value := map[int][]byte{}
	for _, m := range mats {
		t, ok := a.Mats[m.Item]
		if !ok || l.Slots[t.Cls] == nil {
			continue
		}
		g := uuid.NewSHA1(uuid.NameSpaceURL, []byte(fmt.Sprintf("%x:%s:%s", i.guid, m.Item, names[t.Cls])))
		el := bytes.Clone(t.Raw)
		copy(el[t.GUID:], g[:])
		for path, offsets := range t.Parts {
			part := uuid.NewSHA1(uuid.NameSpaceOID, []byte(fmt.Sprintf("%x/part%s", g[:], path)))
			for _, off := range offsets {
				copy(el[off:], part[:])
			}
		}
		if t.Count >= 0 {
			le.PutUint32(el[t.Count:], uint32(max(1, int64(m.Count))))
		}
		stamp := uint64(i.created) * 10_000_000
		le.PutUint64(el[t.Created:], 116444736000000000+stamp)
		le.PutUint64(el[t.Modified:], 621355968000000000+stamp)
		value[t.Cls] = el
	}
	var edits []byteEdit
	for cls, span := range l.Slots {
		v, ok := value[cls]
		if !ok {
			v = []byte{0}
		}
		edits = append(edits, byteEdit{span[0], span[1], v})
	}
	return edits, nil
}

var loadCraftAssets = sync.OnceValues(func() (craftAssets, error) {
	var a craftAssets
	return a, decodeGzipJSON(craftRenderData, &a)
})

type byteEdit struct {
	start, end int
	value      []byte
}

// encodeName is a nullable string: a 1-byte or a 4-byte length.
func encodeName(span []int, v string) ([]byte, error) {
	if span[1]-span[0] == 4 {
		return append(le.AppendUint32(nil, uint32(len(v))), v...), nil
	}
	if len(v) > 254 {
		return nil, errors.New("名称过长。")
	}
	return append([]byte{byte(len(v))}, v...), nil
}

func putFloat(b []byte, span []int, v float64) {
	if span[1]-span[0] == 8 {
		le.PutUint64(b[span[0]:], math.Float64bits(v))
	} else {
		le.PutUint32(b[span[0]:], math.Float32bits(float32(v)))
	}
}

// feedArrays is items._apply_feed_parts: base (121), additive (122) and
// aroma (123) elements in the arrays named "50", "51" and "52".
func feedArrays(l feedLayout, p *feedParts) ([]byteEdit, error) {
	array := func(span []int, name string, items [][]byte) ([]byteEdit, error) {
		if span == nil {
			return nil, nil
		}
		out := le.AppendUint16([]byte{3, 2, name[0], name[1]}, uint16(len(items)))
		for _, el := range items {
			out = append(out, el...)
		}
		return []byteEdit{{span[0], span[1], out}}, nil
	}
	element := func(t uint32, sid string, null bool) ([]byte, error) {
		if len(sid) > 254 {
			return nil, errors.New("成分名称过长。")
		}
		out := append(le.AppendUint32([]byte{1}, t), byte(len(sid)))
		out = append(out, sid...)
		if null {
			out = append(out, 0xff)
		}
		return out, nil
	}
	var base, adds, aroma [][]byte
	for _, list := range []struct {
		src  []string
		t    uint32
		dest *[][]byte
	}{{p.Base, 121, &base}, {p.Aroma, 123, &aroma}} {
		for _, sid := range list.src {
			if sid == "" {
				continue
			}
			el, err := element(list.t, sid, false)
			if err != nil {
				return nil, err
			}
			*list.dest = append(*list.dest, el)
		}
	}
	for _, entry := range p.Adds {
		if len(entry) == 0 {
			continue
		}
		sid, _ := entry[0].(string)
		if sid == "" {
			continue
		}
		el, err := element(122, sid, true)
		if err != nil {
			return nil, err
		}
		adds = append(adds, el)
	}
	var out []byteEdit
	for _, a := range []struct {
		span  []int
		name  string
		items [][]byte
	}{{l.Base, "50", base}, {l.Adds, "51", adds}, {l.Aroma, "52", aroma}} {
		e, err := array(a.span, a.name, a.items)
		if err != nil {
			return nil, err
		}
		out = append(out, e...)
	}
	return out, nil
}

func readFeedParts(tx *sql.Tx, user int64, guid string) (*feedParts, error) {
	var raw string
	err := tx.QueryRow("SELECT parts FROM item_parts WHERE userid=? AND guid=?", user, []byte(guid)).Scan(&raw)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var p feedParts
	if json.Unmarshal([]byte(raw), &p) != nil {
		return nil, nil
	}
	return &p, nil
}

var pvaStickDefault = map[string]int64{"pva_stick_s": 1, "pva_stick_m": 2, "pva_stick_l": 5}

// applyCraftMeta writes the crafted metadata into an owned item's element.
func (s *service) applyCraftMeta(tx *sql.Tx, user int64, i packItem, b []byte) ([]byte, error) {
	if !i.owned || i.tpl == nil || len(b) != len(i.tpl.Raw) {
		return b, nil
	}
	a, err := loadCraftAssets()
	if err != nil {
		return nil, err
	}
	l, ok := a.Render[i.tpl.ID]
	if !ok {
		return b, nil
	}
	var edits []byteEdit
	if l.Maker != nil {
		var name string
		err = tx.QueryRow("SELECT name FROM item_maker WHERE userid=? AND guid=?", user, []byte(i.guid)).Scan(&name)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return nil, err
		}
		if name != "" {
			v, err := encodeName(l.Maker, name)
			if err != nil {
				return nil, err
			}
			edits = append(edits, byteEdit{l.Maker[0], l.Maker[1], v})
		}
	}
	var parts *feedParts
	if l.Feed != nil || l.Stick != nil || l.Pellet != nil || l.Baitfish != nil || l.Specimen != nil {
		if parts, err = readFeedParts(tx, user, i.guid); err != nil {
			return nil, err
		}
	}
	switch {
	case l.Baitfish != nil && parts != nil && parts.BaitfishLength != nil && parts.BaitfishWeight != nil:
		putFloat(b, l.Baitfish.Length, *parts.BaitfishLength)
		putFloat(b, l.Baitfish.Weight, *parts.BaitfishWeight)
	case l.Specimen != nil && parts != nil && parts.SpecimenFish != nil:
		fish, err := specimenFish(parts.SpecimenFish)
		if err != nil {
			return nil, err
		}
		rules, err := s.catalog.market.load()
		if err != nil {
			return nil, err
		}
		el, err := fish.elementIn(rules, fishRevision(), keepDefaults, nil, 5)
		if err != nil {
			return nil, err
		}
		name, err := encodeName(l.Specimen.Name, parts.SpecimenName)
		if err != nil {
			return nil, err
		}
		edits = append(edits, byteEdit{l.Specimen.Fish[0], l.Specimen.Fish[1], el}, byteEdit{l.Specimen.Name[0], l.Specimen.Name[1], name})
	case l.Feed != nil:
		if l.Feed.Mass != nil {
			putFloat(b, l.Feed.Mass, float64(max(0, i.count)*10))
		}
		if parts != nil {
			e, err := feedArrays(*l.Feed, parts)
			if err != nil {
				return nil, err
			}
			edits = append(edits, e...)
		}
	case l.Stick != nil && (parts != nil || i.flat && l.Stick.Flat != nil):
		p := parts
		if p == nil {
			p = &feedParts{}
		}
		qty := p.Qty
		if qty <= 0 {
			qty = pvaStickDefault[i.tpl.ID]
			if qty == 0 {
				qty = 1
			}
		}
		putFloat(b, l.Stick.Mass, float64(qty*10))
		mix := func(dst []byte, in feedLayout) ([]byteEdit, error) {
			if in.Mass != nil {
				putFloat(dst, in.Mass, float64(qty*feedStack*10))
			}
			if in.Count != nil {
				le.PutUint32(dst[in.Count[0]:], uint32(qty*feedStack))
			}
			return feedArrays(in, p)
		}
		if i.flat && l.Stick.Flat != nil {
			inner := bytes.Clone(l.Stick.Flat.Raw)
			for path, offsets := range l.Stick.Flat.Parts {
				part := uuid.NewSHA1(uuid.NameSpaceOID, []byte(fmt.Sprintf("%x/part%s", i.guid, path)))
				for _, off := range offsets {
					copy(inner[off:], part[:])
				}
			}
			e, err := mix(inner, l.Stick.Flat.Inner)
			if err != nil {
				return nil, err
			}
			edits = append(edits, byteEdit{l.Stick.Span[0], l.Stick.Span[1], spliceEdits(inner, e)})
		} else {
			e, err := mix(b, l.Stick.Inner)
			if err != nil {
				return nil, err
			}
			edits = append(edits, e...)
		}
	case l.Pellet != nil && parts != nil && len(parts.Base) > 0 && parts.Base[0] != "":
		v, err := encodeName(l.Pellet, parts.Base[0])
		if err != nil {
			return nil, err
		}
		edits = append(edits, byteEdit{l.Pellet[0], l.Pellet[1], v})
	}
	if l.Slots != nil {
		e, err := leaderSlots(tx, user, i, l, a)
		if err != nil {
			return nil, err
		}
		edits = append(edits, e...)
	}
	if l.Strength != nil {
		var kg float64
		err = tx.QueryRow("SELECT kg FROM item_strength WHERE userid=? AND guid=?", user, []byte(i.guid)).Scan(&kg)
		if err == nil {
			putFloat(b, l.Strength, kg)
		} else if !errors.Is(err, sql.ErrNoRows) {
			return nil, err
		}
	}
	return spliceEdits(b, edits), nil
}

// spliceEdits applies the edits from the back so earlier offsets stay valid.
func spliceEdits(b []byte, edits []byteEdit) []byte {
	slices.SortFunc(edits, func(x, y byteEdit) int { return y.start - x.start })
	for _, e := range edits {
		b = slices.Concat(b[:e.start], e.value, b[e.end:])
	}
	return b
}
