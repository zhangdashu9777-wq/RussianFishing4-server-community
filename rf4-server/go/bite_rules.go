package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
)

// Data files behind the baseline's biterandom, fishfight, fishstamina and
// biteforce modules. Every file is re-read when its size or mtime changes,
// matching the baseline's hot reload.
type biteData struct {
	dir    string
	mu     sync.Mutex
	stamps []fileStamp
	cur    *biteTables
}

type biteTables struct {
	random     map[string]json.RawMessage
	places     map[string]map[string]json.RawMessage
	thresholds map[string]thresholdRow
	fight      *fightRules
	forces     map[string]forceSample
	pullK      pullTable
	curves     map[string][][]float64
	lure       lureRules
	rigNames   map[int]string
	named      bool
}

type weighted struct {
	key string
	w   float64
}

type thresholdRow struct {
	NameCN   string  `json:"name_cn"`
	Rarity   string  `json:"rarity"`
	Trophy   float64 `json:"trophy_g"`
	Super    float64 `json:"super_trophy_g"`
	Record   float64 `json:"max_record_g"`
	hasValue bool
}

type forceSample struct {
	Force  float64
	Stages []map[string]float64
}

type pullTable struct {
	slope, fallback float64
	species         map[string]float64
	groups          []struct {
		name    string
		members map[string]bool
	}
	groupK map[string]float64
}

type lureRules struct {
	minDelay, trolling, sea [2]float64
	near, far, nearS, farS  float64
	noState, memory         float64
	fast                    map[string]bool
	// The state a freshwater lure group needs before it bites.
	enabled      bool
	defaultNeed  string
	groups       map[string]string
	noStateNeeds []string
}

var lureNeeds = []string{"moving", "action", "active", "any"}

var biteFiles = []string{"bite_random.json", "fish_thresholds.json", "fish_fight.json", "official_force_calibration.json",
	"fish_pull_k.json", "fight_curves_sets.json", "lure_state.json", "rig_mounts.json", "namedfish_rules.json"}

func (d *biteData) load() (*biteTables, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	var stamps []fileStamp
	for _, name := range biteFiles {
		if fi, err := os.Stat(filepath.Join(d.dir, name)); err == nil {
			stamps = append(stamps, fileStamp{name, fi.Size(), fi.ModTime().UnixNano()})
		}
	}
	if d.cur != nil && slicesEqualStamps(d.stamps, stamps) {
		return d.cur, nil
	}
	t, err := readBiteTables(d.dir)
	if err != nil {
		return nil, err
	}
	d.cur, d.stamps = t, stamps
	return t, nil
}

func slicesEqualStamps(a, b []fileStamp) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func readJSON(dir, name string, v any) error {
	raw, err := os.ReadFile(filepath.Join(dir, name))
	if err != nil {
		return err
	}
	return json.Unmarshal(bytes.TrimPrefix(raw, []byte("\xef\xbb\xbf")), v)
}

func readBiteTables(dir string) (*biteTables, error) {
	t := &biteTables{}
	if err := readJSON(dir, "bite_random.json", &t.random); err != nil {
		return nil, err
	}
	if raw := t.random["places"]; raw != nil {
		if err := json.Unmarshal(raw, &t.places); err != nil {
			return nil, err
		}
	}
	var th struct{ Fish map[string]thresholdRow }
	if err := readJSON(dir, "fish_thresholds.json", &th); err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	t.thresholds = th.Fish
	fight, err := readFightRules(dir)
	if err != nil {
		return nil, err
	}
	t.fight = fight
	var forces struct {
		Schema  int `json:"schema_version"`
		Samples map[string]forceSample
	}
	if err := readJSON(dir, "official_force_calibration.json", &forces); err != nil || forces.Schema != 1 {
		return nil, errors.New("unsupported official force calibration")
	}
	t.forces = forces.Samples
	if t.pullK, err = readPullK(dir); err != nil {
		return nil, err
	}
	var curves struct {
		Pools map[string]json.RawMessage
	}
	if err := readJSON(dir, "fight_curves_sets.json", &curves); err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	t.curves = map[string][][]float64{}
	for name, raw := range curves.Pools {
		var entry struct{ Rows [][]float64 }
		if json.Unmarshal(raw, &entry) != nil || entry.Rows == nil {
			_ = json.Unmarshal(raw, &entry.Rows)
		}
		if len(entry.Rows) > 0 {
			t.curves[name] = entry.Rows
		}
	}
	t.lure = readLure(dir)
	var mounts struct{ Types map[int]string }
	_ = readJSON(dir, "rig_mounts.json", &mounts)
	t.rigNames = mounts.Types
	var named struct {
		Enabled bool
		Mode    string
	}
	_ = readJSON(dir, "namedfish_rules.json", &named)
	t.named = named.Enabled && (named.Mode == "all_super" || named.Mode == "named")
	return t, nil
}

func readPullK(dir string) (pullTable, error) {
	var raw struct {
		Schema   int                `json:"schema_version"`
		Slope    float64            `json:"ln_slope"`
		Fallback float64            `json:"fallback_k0"`
		Species  map[string]float64 `json:"species_k0"`
		GroupK   map[string]float64 `json:"group_k0"`
		Groups   json.RawMessage
	}
	var t pullTable
	if err := readJSON(dir, "fish_pull_k.json", &raw); err != nil || raw.Schema != 1 {
		return t, errors.New("unsupported fish pull k table")
	}
	t.slope, t.fallback = raw.Slope, raw.Fallback
	if t.slope == 0 {
		t.slope = 0.35
	}
	if t.fallback == 0 {
		t.fallback = 17.5
	}
	t.species = map[string]float64{}
	for k, v := range raw.Species {
		t.species[strings.ReplaceAll(k, ".", "_")] = v
	}
	t.groupK = raw.GroupK
	groups, err := orderedRaw(raw.Groups)
	if err != nil {
		return t, err
	}
	for _, g := range groups {
		var ids []string
		_ = json.Unmarshal(g.raw, &ids)
		members := map[string]bool{}
		for _, id := range ids {
			members[strings.ReplaceAll(id, ".", "_")] = true
		}
		t.groups = append(t.groups, struct {
			name    string
			members map[string]bool
		}{g.key, members})
	}
	return t, nil
}

func readLure(dir string) lureRules {
	l := lureRules{minDelay: [2]float64{1, 3}, trolling: [2]float64{10, 25}, sea: [2]float64{5, 15},
		near: 10, far: 100, nearS: 3, farS: 15, noState: 0.2, memory: 5,
		fast:    map[string]bool{"atl_herring": true, "makrel": true, "sardina_p": true, "s_saurus": true},
		enabled: true, defaultNeed: "active", noStateNeeds: []string{"active"},
		groups: map[string]string{"旋转亮片": "moving", "复合亮片": "moving", "维基虫": "any"}}
	var raw map[string]json.RawMessage
	if readJSON(dir, "lure_state.json", &raw) != nil {
		return l
	}
	if v, ok := raw["enabled"]; ok {
		var on pyTruthy
		_ = on.UnmarshalJSON(v)
		l.enabled = bool(on)
	}
	var need string
	if json.Unmarshal(raw["default_need"], &need) == nil && need != "" {
		l.defaultNeed = "active"
		if need = strings.ToLower(need); slices.Contains(lureNeeds, need) {
			l.defaultNeed = need
		}
	}
	var groups map[string]string
	if json.Unmarshal(raw["groups"], &groups) == nil {
		for name, v := range groups {
			if v = strings.ToLower(v); slices.Contains(lureNeeds, v) {
				l.groups[name] = v
			}
		}
	}
	var needs []string
	if json.Unmarshal(raw["no_state_needs"], &needs) == nil {
		l.noStateNeeds = nil
		for _, v := range needs {
			if v = strings.ToLower(v); slices.Contains(lureNeeds, v) {
				l.noStateNeeds = append(l.noStateNeeds, v)
			}
		}
	}
	pair := func(key string, def [2]float64) [2]float64 {
		var v []float64
		if json.Unmarshal(raw[key], &v) != nil || len(v) < 2 {
			return def
		}
		return [2]float64{max(0, min(v[0], v[1])), max(0, max(v[0], v[1]))}
	}
	l.minDelay, l.trolling, l.sea = pair("min_delay_s", l.minDelay), pair("trolling_delay_s", l.trolling), pair("sea_bite_delay_s", l.sea)
	var chance float64
	if json.Unmarshal(raw["no_state_chance"], &chance) == nil {
		l.noState = max(0, min(1, chance))
	}
	var memory float64
	if json.Unmarshal(raw["memory_s"], &memory) == nil {
		l.memory = max(0, memory)
	}
	var dist struct {
		Near  *float64 `json:"near_m"`
		Far   *float64 `json:"far_m"`
		NearS *float64 `json:"near_s"`
		FarS  *float64 `json:"far_s"`
	}
	if json.Unmarshal(raw["distance_delay_s"], &dist) == nil && dist.Near != nil && dist.Far != nil && dist.NearS != nil && dist.FarS != nil &&
		*dist.Far > *dist.Near && *dist.NearS >= 0 && *dist.FarS >= *dist.NearS {
		l.near, l.far, l.nearS, l.farS = *dist.Near, *dist.Far, *dist.NearS, *dist.FarS
	}
	if v, ok := raw["sea_fast_species"]; ok && string(v) != "null" {
		var list []string
		var one string
		if json.Unmarshal(v, &one) == nil {
			list = []string{one}
		} else if json.Unmarshal(v, &list) != nil {
			return l
		}
		l.fast = map[string]bool{}
		for _, s := range list {
			if s = strings.TrimSpace(s); s != "" {
				l.fast[s] = true
			}
		}
	}
	return l
}

// The baseline's distance_delay: linear between the near and far bounds.
func (l lureRules) distanceDelay(meters float64) float64 {
	switch {
	case math.IsNaN(meters) || math.IsInf(meters, 0):
		return (l.nearS + l.farS) / 2
	case meters <= l.near:
		return l.nearS
	case meters >= l.far:
		return l.farS
	}
	return l.nearS + (l.farS-l.nearS)*(meters-l.near)/(l.far-l.near)
}

type orderedEntry struct {
	key string
	raw json.RawMessage
}

// JSON object members in file order; Python dicts iterate in this order and
// weighted draws depend on it.
func orderedRaw(raw json.RawMessage) ([]orderedEntry, error) {
	if len(raw) == 0 || string(raw) == "null" {
		return nil, nil
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	tok, err := dec.Token()
	if err != nil || tok != json.Delim('{') {
		return nil, errors.New("expected JSON object")
	}
	var out []orderedEntry
	for dec.More() {
		key, err := dec.Token()
		if err != nil {
			return nil, err
		}
		var v json.RawMessage
		if err = dec.Decode(&v); err != nil {
			return nil, err
		}
		out = append(out, orderedEntry{key.(string), v})
	}
	return out, nil
}

func jsonFloat(raw json.RawMessage) (float64, bool) {
	var v float64
	if json.Unmarshal(raw, &v) == nil {
		return v, true
	}
	var s string
	if json.Unmarshal(raw, &s) != nil {
		return 0, false
	}
	return parsePyFloat(s)
}

func parsePyFloat(s string) (float64, bool) {
	var v float64
	if err := json.Unmarshal([]byte(strings.TrimSpace(s)), &v); err != nil {
		return 0, false
	}
	return v, true
}

// ---- rig styles -----------------------------------------------------------

var floatRigs = map[int]bool{1: true, 2: true, 3: true, 4: true, 21: true, 30: true, 31: true, 33: true}
var bottomRigs = map[int]bool{12: true, 13: true, 14: true, 15: true, 16: true, 17: true, 18: true, 24: true, 25: true,
	26: true, 27: true, 28: true, 29: true, 32: true, 34: true}

const (
	styleFloat  = "手竿"
	styleBottom = "水底"
	styleLure   = "路亚"
	styleSea    = "海图"
)

func rigStyle(kind int) string {
	switch {
	case kind >= 50:
		return styleSea
	case floatRigs[kind]:
		return styleFloat
	case bottomRigs[kind]:
		return styleBottom
	}
	return styleLure
}

// lmjpapepndf by rig family; nil keeps the configured value.
func (t *biteTables) rigFactor(kind int) *float64 {
	name := strings.ToLower(t.rigNames[kind])
	if kind == 0 || name == "" {
		return nil
	}
	v := 0.0
	switch {
	case strings.Contains(name, "bottom"):
		v = 0.97
	case strings.Contains(name, "float"):
		v = 1
	default:
		found := false
		for _, k := range []string{"lure", "pilker", "jig", "texas", "carolina", "drop"} {
			found = found || strings.Contains(name, k)
		}
		if !found {
			return nil
		}
		v = 1
	}
	return &v
}

// ---- fish fight plan ------------------------------------------------------

type fightMode struct {
	Limit    float64            `json:"equipment_limit_kgf"`
	Knee     float64            `json:"weight_knee_kg"`
	RefUpper float64            `json:"reference_upper_multiplier"`
	Large    float64            `json:"large_exponent"`
	Override map[string]float64 `json:"native_override"`
}
type fightProfile struct {
	Steady  *float64           `json:"steady_ratio"`
	Stamina *float64           `json:"stamina_multiplier"`
	Burst   *float64           `json:"burst_seconds"`
	Recover *float64           `json:"recovery_seconds"`
	Native  map[string]float64 `json:"native"`
}
type fightSpecies struct {
	Mode    string
	Profile string
	Upper   float64  `json:"upper_multiplier"`
	Valuabl float64  `json:"valuable_kg"`
	Trophy  float64  `json:"trophy_kg"`
	Super   *float64 `json:"super_kg"`
	Max     float64  `json:"max_kg"`
}
type fightRules struct {
	Globals struct {
		Small   float64 `json:"small_exponent"`
		Knee    float64 `json:"knee_load_ratio"`
		Base    float64 `json:"stamina_base"`
		WExp    float64 `json:"stamina_weight_exponent"`
		Overld  float64 `json:"overload_stamina_factor"`
		present bool
	}
	Modes    map[string]fightMode
	Profiles map[string]fightProfile
	Species  map[string]fightSpecies
}

var nativeProfileFields = map[string]bool{"hlmajchojod": true, "hdbmdboaecp": true, "mgcgpgcjmil": true,
	"oeflihacoij": true, "gjebjkpbigo": true, "obephhmklbi": true}

func readFightRules(dir string) (*fightRules, error) {
	var raw struct {
		Schema  int `json:"schema_version"`
		Enabled *bool
		fightRules
	}
	if err := readJSON(dir, "fish_fight.json", &raw); err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, nil
	}
	if raw.Schema != 1 || raw.Enabled == nil || !*raw.Enabled {
		return nil, nil
	}
	r := raw.fightRules
	return &r, nil
}

func positive(v float64) bool { return v > 0 && !math.IsInf(v, 0) && !math.IsNaN(v) }

// fishfight.plan's native behaviour; nil retains the legacy values.
func (r *fightRules) plan(species string, weightG int64) map[string]float64 {
	if r == nil || species == "" || weightG <= 0 {
		return nil
	}
	row, ok := r.Species[species]
	if !ok || row.Super != nil && !(row.Trophy < *row.Super && *row.Super < row.Max) {
		return nil
	}
	profile, pok := r.Profiles[row.Profile]
	mode, mok := r.Modes[row.Mode]
	g := r.Globals
	if !pok || !mok || profile.Steady == nil || profile.Stamina == nil || !positive(mode.Knee) || !positive(mode.Limit) ||
		!positive(row.Trophy) || !positive(row.Upper) || !positive(mode.RefUpper) || !(row.Valuabl < row.Trophy && row.Trophy < row.Max) {
		return nil
	}
	for k := range profile.Native {
		if !nativeProfileFields[k] {
			return nil
		}
	}
	weight := float64(weightG) / 1000
	relative := weight / mode.Knee
	exponent := g.Small
	if relative > 1 {
		exponent = mode.Large
	}
	basePeak := mode.Limit * g.Knee * math.Pow(relative, exponent) * math.Sqrt(row.Upper/mode.RefUpper)
	overload := max(0, basePeak/mode.Limit-1)
	factor := 1 / (1 + g.Overld*overload)
	stamina := g.Base * math.Pow(weight/row.Trophy, g.WExp) * *profile.Stamina * factor
	native := map[string]float64{}
	for k, v := range profile.Native {
		native[k] = v
	}
	for k, v := range mode.Override {
		native[k] = v
	}
	native["odbiihjlfop"] = basePeak * 1000 * (stamina / 100)
	native["lcejaaenejf"] = 1.5
	return native
}

// ---- fish stamina (official constants) ------------------------------------

var staminaRate = map[string]float64{"merlang": 10.50, "piksha": 6.39, "s.bream": 5.87, "b_gill": 4.07, "taran": 3.55,
	"din_l_carp": 2.77, "n.pike": 2.76, "perch": 2.75, "c.carp": 2.52, "c.roach": 2.51, "g_carp": 2.44,
	"crucian": 2.29, "carp": 2.10, "b_carp": 2.09}
var f6Table = map[string]float64{"n.pike": 0.80, "perch": 0.70, "g_carp": 0.70, "b_carp": 0.70, "carp": 0.65,
	"din_l_carp": 0.65, "c.roach": 0.50, "taran": 0.50, "b_gill": 0.50, "merlang": 0.50, "piksha": 0.50,
	"crucian": 0.55, "c.carp": 0.40, "s.bream": 0.30}
var f6Step = map[string][2]float64{"perch": {500, 0.80}, "crucian": {450, 0.60}}

type archetypeRow struct {
	words []string
	mult  float64
	pool  string
}

var archetypes = []archetypeRow{
	{[]string{"shark", "katran", "lamna", "cetorhinus", "somniosus"}, 1.55, "e.chub"},
	{[]string{"catfish", "burbot", "bullhead", "wels", "som"}, 1.65, "e.chub"},
	{[]string{"sturgeon", "beluga", "kaluga", "sterlet", "osetr"}, 1.75, "e.chub"},
	{[]string{"salmon", "trout", "char", "taimen", "lenok", "nelma", "omul", "muksun", "peled", "ripus", "vendace",
		"smelt", "keta", "nerka", "golets", "grayling"}, 1.28, "e.chub"},
	{[]string{"pike", "zander", "walleye", "perch", "barsch", "orfe", "asp", "ruffe", "piksha", "sander"}, 0.95, "perch"},
	{[]string{"eel", "lamprey", "conger"}, 0.92, "a.sleeper"},
	{[]string{"carp", "bream", "tench", "barbel", "buffalo", "karasekarp"}, 1.38, "c.carp"},
	{[]string{"roach", "rudd", "dace", "bleak", "gudgeon", "minnow", "vendace", "sabrefish", "shemaya", "zubatka",
		"vobla", "stickleback"}, 0.72, "c.roach"},
	{[]string{"cod", "herring", "mackerel", "makrel", "tuna", "thynnus", "halibut", "kambala", "coalfish", "pollachius",
		"merluza", "molva", "hake", "saithe", "turbot", "flounder", "scorpius", "zoarces"}, 1.18, "perch"},
}

func lookupSpecies[V any](table map[string]V, key string) (V, bool) {
	for _, name := range []string{key, strings.ReplaceAll(key, ".", "_"), strings.ReplaceAll(key, "_", ".")} {
		if v, ok := table[name]; ok {
			return v, true
		}
	}
	var zero V
	return zero, false
}

func archetype(species string) (float64, string) {
	key := strings.ToLower(strings.TrimSpace(species))
	for _, a := range archetypes {
		for _, w := range a.words {
			if strings.Contains(key, w) {
				return a.mult, a.pool
			}
		}
	}
	return 1, "crucian"
}

func (t *biteTables) maxWeightKg(species string) float64 {
	key := strings.ToLower(strings.TrimSpace(species))
	if row, ok := lookupSpecies(t.thresholds, key); ok && row.Record > 0 {
		return row.Record / 1000
	}
	if t.fight != nil {
		if row, ok := lookupSpecies(t.fight.Species, key); ok {
			return row.Max
		}
	}
	return 0
}

func (t *biteTables) staminaPool(species string, weightG int64) float64 {
	key := strings.ToLower(strings.TrimSpace(species))
	if rate, ok := lookupSpecies(staminaRate, key); ok {
		return rate * float64(weightG)
	}
	mult, _ := archetype(species)
	ratio := 0.5
	if maxKg := t.maxWeightKg(species); maxKg > 0 {
		ratio = max(0.03, min(1, float64(weightG)/1000/maxKg))
	}
	return 2.3880400747623083 * float64(weightG) * (mult * (0.66 + 0.58*math.Sqrt(ratio)))
}

func initialStaminaRatio(species string, weightG int64) float64 {
	key := strings.ToLower(strings.TrimSpace(species))
	base, ok := lookupSpecies(f6Table, key)
	if !ok {
		return 0.5628187656402588
	}
	if step, ok := lookupSpecies(f6Step, key); ok && float64(weightG) >= step[0] {
		return step[1]
	}
	return base
}

// ---- official force calibration -------------------------------------------

var stageColumns = [19]string{"fopbhlmkcpe", "aiobpbocjjg", "bjfefmobfih", "pabfoglopio", "ficekblljic", "gjebjkpbigo",
	"aojbojfcjam", "mfmgipnjmjh", "cpglhiegahi", "fanpgngohlp", "oeedloepfdm", "inpnojfjggg", "bdgcidiaihk",
	"fgkkoaameeh", "hkjohejlkgo", "opichdlalhg", "hlbkfjnodei", "pkllkbnojof", "leeiddmpnbl"}

type stage [19]float64

func (t *biteTables) pullNewtons(species string, weightG int64) (float64, error) {
	if weightG <= 0 {
		return 0, errors.New("invalid physical fish weight")
	}
	w := float64(weightG) / 1000
	sid := strings.ReplaceAll(species, ".", "_")
	k0, ok := t.pullK.species[sid]
	if !ok {
		k0 = t.pullK.fallback
		for _, g := range t.pullK.groups {
			if v, found := t.pullK.groupK[g.name]; g.members[sid] && found {
				k0 = v
				break
			}
		}
	}
	force := w * max(1, k0+t.pullK.slope*math.Log(w))
	if !(force > 0 && force <= math.MaxFloat32) {
		return 0, errors.New("force outside native float range")
	}
	return force, nil
}

// biteforce.calibrated: native force and the scaled stage curve.
func (t *biteTables) calibrated(species string, weightG int64) (float64, []stage, error) {
	pull, err := t.pullNewtons(species, weightG)
	if err != nil {
		return 0, nil, err
	}
	scaleSample := func(s forceSample) ([]stage, error) {
		scale := pull / s.Force
		out := make([]stage, len(s.Stages))
		for i, row := range s.Stages {
			for c, name := range stageColumns {
				v := row[name]
				if c == 8 || c == 9 {
					v *= scale
					if math.IsInf(v, 0) || math.IsNaN(v) || math.Abs(v) > math.MaxFloat32 {
						return nil, errors.New("stage force outside native float range")
					}
				}
				out[i][c] = v
			}
		}
		return out, nil
	}
	norm := strings.ReplaceAll(species, ".", "_")
	for _, key := range sortedKeys(t.forces) {
		if strings.ReplaceAll(key, ".", "_") == norm {
			s, err := scaleSample(t.forces[key])
			return pull, s, err
		}
	}
	key := strings.ToLower(strings.TrimSpace(species))
	_, pool := archetype(species)
	rows, ok := lookupSpecies(t.curves, key)
	if !ok {
		rows = t.curves[pool]
	}
	if len(rows) > 0 {
		base := rows[0][8]
		if !positive(base) {
			return 0, nil, errors.New("fight curve pool has no tension anchor")
		}
		scale := pull / base
		out := make([]stage, len(rows))
		for i, row := range rows {
			if len(row) != 19 {
				return 0, nil, errors.New("fight curve row must have 19 columns")
			}
			for c := range 19 {
				v := row[c]
				switch c {
				case 8, 9:
					v *= scale
				case 0, 15, 16, 17, 18:
					v = math.Trunc(v)
				}
				out[i][c] = v
			}
		}
		return pull, out, nil
	}
	carp, ok := t.forces["c.carp"]
	if !ok {
		return 0, nil, errors.New("missing c.carp force sample")
	}
	s, err := scaleSample(carp)
	return pull, s, err
}
