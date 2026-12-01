package main

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
)

// Scalar fields of gkfghccolil (type 27) in serializer order, after the fish
// GUID, species string and size byte. Kinds: f = float32, i = int32, b = bool.
var biteScalars = []struct {
	name string
	kind byte
}{
	{"hkgndoipdlc", 'f'}, {"daknlhmlpbj", 'i'}, {"odbiihjlfop", 'f'}, {"oeflihacoij", 'f'}, {"ajknpjhphkj", 'b'},
	{"fanpgngohlp", 'f'}, {"ehankclajep", 'f'}, {"gjebjkpbigo", 'f'}, {"hlmajchojod", 'f'}, {"cbbkdlclmfg", 'f'},
	{"obephhmklbi", 'f'}, {"lcejaaenejf", 'f'}, {"hdbmdboaecp", 'f'}, {"ljamphapcmd", 'f'}, {"lodbpnehbnm", 'f'},
	{"lmjpapepndf", 'f'}, {"mgcgpgcjmil", 'f'}, {"adiddjkcdan", 'f'},
}

// The official 14/14 sample; untouched fields are replayed byte for byte.
type biteTemplate struct {
	prefix  []byte // 03 03 "524"
	scalars map[string]float64
	size    byte
	species string
	trailer []byte // oajeeklppia, cakmkehfkfk and aebkednfafb
	hookAt  int    // offset of cakmkehfkfk inside trailer
	tail    []byte
}

func loadBiteTemplate(dataDir string) (*biteTemplate, error) {
	raw, err := os.ReadFile(filepath.Join(dataDir, "templates", "push.json"))
	if err != nil {
		return nil, err
	}
	var doc map[string]json.RawMessage
	if err = json.Unmarshal(raw, &doc); err != nil {
		return nil, err
	}
	var bite struct{ Payload string }
	if err = json.Unmarshal(doc["14/14"], &bite); err != nil {
		return nil, err
	}
	b, err := hex.DecodeString(bite.Payload)
	if err != nil {
		return nil, err
	}
	return parseBiteTemplate(b)
}

func parseBiteTemplate(b []byte) (*biteTemplate, error) {
	invalid := errors.New("invalid 14/14 template")
	if len(b) < 29 || !bytes.Equal(b[:5], []byte{3, 3, '5', '2', '4'}) || b[5] != 2 || b[7] != 0x0c || b[24] != 1 || le.Uint32(b[25:]) != 27 {
		return nil, invalid
	}
	t := &biteTemplate{prefix: b[:5], scalars: map[string]float64{}}
	p := 29 + 16
	str8 := func() (string, bool) {
		if p >= len(b) {
			return "", false
		}
		n := int(b[p])
		if n == 0xff {
			p++
			return "", true
		}
		if p+1+n > len(b) {
			return "", false
		}
		s := string(b[p+1 : p+1+n])
		p += 1 + n
		return s, true
	}
	var ok bool
	if t.species, ok = str8(); !ok || p >= len(b) {
		return nil, invalid
	}
	t.size = b[p]
	p++
	for _, f := range biteScalars {
		width := 4
		if f.kind == 'b' {
			width = 1
		}
		if p+width > len(b) {
			return nil, invalid
		}
		switch f.kind {
		case 'f':
			t.scalars[f.name] = float64(math.Float32frombits(le.Uint32(b[p:])))
		case 'i':
			t.scalars[f.name] = float64(int32(le.Uint32(b[p:])))
		default:
			t.scalars[f.name] = float64(b[p])
		}
		p += width
	}
	// Stage curve array: 03 "27" u16 count, each 01 u32 26 + 2+14*4+4*4 bytes.
	if p+6 > len(b) || b[p] != 3 || b[p+1] != 2 || b[p+2] != '2' || b[p+3] != '7' {
		return nil, invalid
	}
	n := int(le.Uint16(b[p+4:]))
	p += 6 + n*(5+2+18*4)
	start := p
	if _, ok = str8(); !ok || p+16 >= len(b) {
		return nil, invalid
	}
	t.hookAt = p - start
	p += 16
	switch b[p] {
	case 0:
		p++
	case 1: // nmdlghkombp (1131): species string + int32
		if p+5 > len(b) || le.Uint32(b[p+1:]) != 1131 {
			return nil, invalid
		}
		p += 5
		if _, ok = str8(); !ok || p+4 > len(b) {
			return nil, invalid
		}
		p += 4
	default:
		return nil, invalid
	}
	t.trailer, t.tail = b[start:p], b[p:]
	return t, nil
}

func encodeStages(stages []stage) []byte {
	out := le.AppendUint16([]byte{3, 2, '2', '7'}, uint16(len(stages)))
	for _, s := range stages {
		out = append(out, object(26)...)
		out = le.AppendUint16(out, uint16(int16(s[0])))
		for c := 1; c < 15; c++ {
			out = le.AppendUint32(out, math.Float32bits(float32(s[c])))
		}
		for c := 15; c < 19; c++ {
			out = le.AppendUint32(out, uint32(int32(s[c])))
		}
	}
	return out
}

// bitefish.rewrite_bite for a randomized fish: identity, mass, behaviour and
// the calibrated force curve replace the sample's values.
func (t *biteTemplate) rewrite(tables *biteTables, rod, fishGUID, hook []byte, f *biteFish, rigFactor *float64) ([]byte, error) {
	if len(rod) != 16 || len(fishGUID) != 16 || len(f.Species) > 254 {
		return nil, errors.New("invalid bite identity")
	}
	force, stages, err := tables.calibrated(f.Species, f.PhysicalG)
	if err != nil {
		return nil, err
	}
	v := map[string]float64{}
	for k, x := range t.scalars {
		v[k] = x
	}
	v["hkgndoipdlc"] = f.LengthM
	v["daknlhmlpbj"] = float64(f.PhysicalG)
	v["lmjpapepndf"] = f.RigFactor
	if rigFactor != nil {
		v["lmjpapepndf"] = *rigFactor
	}
	for k, x := range f.Behaviour {
		if _, known := v[k]; known && k != "lmjpapepndf" {
			v[k] = x
		}
	}
	v["fanpgngohlp"] = force
	out := append(append([]byte(nil), t.prefix...), 2, 0, 0x0c)
	out = append(out, rod...)
	out = append(out, object(27)...)
	out = append(out, fishGUID...)
	out = append(out, byte(len(f.Species)))
	out = append(out, f.Species...)
	out = append(out, byte(f.FishSize))
	for _, s := range biteScalars {
		x := v[s.name]
		switch s.kind {
		case 'f':
			if math.IsInf(float64(float32(x)), 0) || math.IsNaN(x) {
				return nil, errors.New("bite value outside float32 range")
			}
			out = le.AppendUint32(out, math.Float32bits(float32(x)))
		case 'i':
			out = le.AppendUint32(out, uint32(int32(x)))
		default:
			if x != 0 {
				out = append(out, 1)
			} else {
				out = append(out, 0)
			}
		}
	}
	out = append(out, encodeStages(stages)...)
	trailer := append([]byte(nil), t.trailer...)
	if len(hook) == 16 {
		copy(trailer[t.hookAt:], hook)
	}
	out = append(out, trailer...)
	return append(out, t.tail...), nil
}
