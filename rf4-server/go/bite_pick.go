package main

import (
	"database/sql"
	"encoding/json"
	"errors"
	"maps"
	"math"
	"slices"
	"strings"
)

// pyRandom draws Python random.random() values from the same MT19937 state.
type pyRandom interface{ uniform() float64 }

func pyUniform(r pyRandom, lo, hi float64) float64 { return lo + (hi-lo)*r.uniform() }

func sortedKeys[V any](m map[string]V) []string { return slices.Sorted(maps.Keys(m)) }

const (
	tierUnder = 1 + iota
	tierValue
	tierStar
	tierSuper
)

// A picked fish: the server-side identity behind one 14/14 bite.
type biteFish struct {
	Species   string
	WeightG   int64
	LengthM   float64
	FishSize  int
	CatchSize int
	Rarity    *int
	Tier      int
	Behaviour map[string]float64
	PhysicalG int64
	ValuableG int64
	TrophyG   int64
	SuperG    int64
	RecordG   int64
	RigFactor float64
	NameCN    string
	PityNode  string
	GUID      []byte
	Payload   []byte // the encoded 14/14, reused verbatim when re-pushed
	// Bait plan: the rig fingerprint at the draw, the hook of the bait the
	// fish took and the star bait's extra delay.
	Equipment string
	BaitHook  []byte
	BaitDelay float64
	// The bait the fish took: its helper arm (0 = main line) and slot.
	BiteArm    *int
	BiteSlot   int
	Place      string
	DistanceM  float64
	BaitOffset float64
}

type sizeTier struct {
	maxG      *float64
	behaviour []orderedEntry
}

type biteConfig struct {
	weights                            []weighted
	rarity                             map[string]json.RawMessage
	fightBalance                       bool
	tiers                              []sizeTier
	underMin, lengthCoef, lengthMin    float64
	lengthMax, swimPerM, swimMax, freq float64
	strength                           [2]float64
	strengthDisplay                    bool
	stamina                            [3]float64 // base, ref_g, gain
	behaviour, override                map[string]float64
	biteSize                           int
	distance, baitOffset, rigFactor    float64
}

var defaultSizeTiers = `[{"name":"小鱼","max_g":3000,"behaviour":{"hlmajchojod":[0.45,0.55],"hdbmdboaecp":[4.0,8.0],"ehankclajep":[1.0,1.5],"gjebjkpbigo":[0.80,0.95],"mgcgpgcjmil":[0.05,0.15],"oeflihacoij":[0.40,0.50]}},
{"name":"中体型鱼","max_g":10000,"behaviour":{"hlmajchojod":[0.60,0.70],"hdbmdboaecp":[10.0,20.0],"ehankclajep":[2.0,2.5],"gjebjkpbigo":[1.00,1.15],"mgcgpgcjmil":[0.25,0.40],"oeflihacoij":[0.50,0.65]}},
{"name":"大体型鱼","max_g":60000,"behaviour":{"hlmajchojod":[0.75,0.85],"hdbmdboaecp":[25.0,40.0],"ehankclajep":[3.5,5.0],"gjebjkpbigo":[1.15,1.25],"mgcgpgcjmil":[0.50,0.70],"oeflihacoij":[0.65,0.75]}},
{"name":"巨物","max_g":300000,"behaviour":{"hlmajchojod":[0.90,0.98],"hdbmdboaecp":[50.0,80.0],"ehankclajep":[6.0,10.0],"gjebjkpbigo":[1.25,1.35],"mgcgpgcjmil":[0.80,0.90],"oeflihacoij":[0.75,0.85]}},
{"name":"超级巨物","max_g":null,"behaviour":{"hlmajchojod":[1.00,1.04],"hdbmdboaecp":[100.0,150.0],"ehankclajep":[10.0,20.0],"gjebjkpbigo":[1.35,1.40],"mgcgpgcjmil":[0.95,1.00],"oeflihacoij":[0.85,0.90]}}]`

func floatOr(raw json.RawMessage, def float64) float64 {
	if v, ok := jsonFloat(raw); ok {
		return v
	}
	return def
}

// biterandom.load_config; nil when random bites are disabled for the map.
func (t *biteTables) config(place string) (*biteConfig, error) {
	var enabled bool
	if json.Unmarshal(t.random["enabled"], &enabled) != nil || !enabled || place == "" {
		return nil, nil
	}
	conf := t.places[place]
	var on *bool
	if json.Unmarshal(conf["enabled"], &on) == nil && on != nil && !*on {
		return nil, nil
	}
	value := func(key string) json.RawMessage {
		if v := conf[key]; v != nil && string(v) != "null" {
			return v
		}
		if v := t.random[key]; v != nil && string(v) != "null" {
			return v
		}
		return nil
	}
	c := &biteConfig{rarity: map[string]json.RawMessage{}, behaviour: map[string]float64{"oeflihacoij": 0.90,
		"hdbmdboaecp": 40, "mgcgpgcjmil": 1, "obephhmklbi": 0.50, "gjebjkpbigo": 1.40}, override: map[string]float64{}}
	weights, err := orderedRaw(conf["species_weights"])
	if err != nil {
		return nil, err
	}
	for _, e := range weights {
		if w, ok := jsonFloat(e.raw); ok {
			c.weights = append(c.weights, weighted{e.key, w})
		} else {
			c.weights = append(c.weights, weighted{e.key, math.NaN()})
		}
	}
	for _, src := range []json.RawMessage{t.random["rarity"], conf["rarity"]} {
		var m map[string]json.RawMessage
		if json.Unmarshal(src, &m) == nil {
			maps.Copy(c.rarity, m)
		}
	}
	var fb bool
	c.fightBalance = json.Unmarshal(value("fight_balance"), &fb) == nil && fb
	tiersRaw := value("size_tiers")
	if tiersRaw == nil {
		tiersRaw = json.RawMessage(defaultSizeTiers)
	}
	var tiers []map[string]json.RawMessage
	_ = json.Unmarshal(tiersRaw, &tiers)
	for _, tier := range tiers {
		behaviour, err := orderedRaw(tier["behaviour"])
		if err != nil || len(behaviour) == 0 {
			continue
		}
		st := sizeTier{behaviour: behaviour}
		if v, ok := jsonFloat(tier["max_g"]); ok {
			v = math.Trunc(v)
			st.maxG = &v
		}
		c.tiers = append(c.tiers, st)
	}
	c.underMin = floatOr(value("under_min_ratio"), 0.05)
	c.lengthCoef = floatOr(value("length_coef"), 0.33)
	c.lengthMin = floatOr(value("length_min_m"), 0.04)
	c.lengthMax = floatOr(value("length_max_m"), 3.0)
	c.strength = [2]float64{5, math.NaN()}
	if raw := value("strength_ratio"); raw != nil {
		var pair []float64
		if json.Unmarshal(raw, &pair) == nil && len(pair) >= 2 {
			c.strength = [2]float64{min(pair[0], pair[1]), max(pair[0], pair[1])}
		} else if v, ok := jsonFloat(raw); ok {
			c.strength = [2]float64{v, math.NaN()}
		}
	}
	from := "physical"
	_ = json.Unmarshal(value("strength_from"), &from)
	c.strengthDisplay = strings.ToLower(from) == "display"
	c.swimPerM = floatOr(value("swim_per_m"), 6.3)
	c.swimMax = floatOr(value("swim_max"), 20)
	c.freq = floatOr(value("freq"), 1.04)
	c.stamina = [3]float64{1.5, 500, 0.25}
	for _, src := range []json.RawMessage{t.random["stamina"], conf["stamina"]} {
		var m map[string]json.RawMessage
		if json.Unmarshal(src, &m) == nil {
			for i, k := range []string{"base", "ref_g", "gain"} {
				if v, ok := m[k]; ok {
					c.stamina[i] = floatOr(v, 0)
				}
			}
		}
	}
	for _, src := range []json.RawMessage{t.random["behaviour"], conf["behaviour"]} {
		var m map[string]float64
		if json.Unmarshal(src, &m) == nil {
			maps.Copy(c.override, m)
		}
	}
	maps.Copy(c.behaviour, c.override)
	c.biteSize = int(floatOr(value("bite_fish_size"), 0))
	c.distance = floatOr(value("distance_m"), 35)
	c.baitOffset = floatOr(value("bait_offset_m"), 0.4)
	c.rigFactor = floatOr(value("rig_factor"), 0.6737)
	return c, nil
}

// ---- pity -----------------------------------------------------------------

type pityConfig struct {
	enabled bool
	cycle   int
	nodes   [4]int
	rare    []string
}

var pityNodes = [4]struct {
	field    string
	tier     int
	rareOnly bool
}{{"star", tierStar, false}, {"super", tierSuper, false}, {"rare_star", tierStar, true}, {"rare_super", tierSuper, true}}

func (t *biteTables) pity() pityConfig {
	p := pityConfig{cycle: 800, nodes: [4]int{200, 600, 700, 800}, rare: []string{"稀有", "罕见"}}
	var raw map[string]json.RawMessage
	if json.Unmarshal(t.random["pity"], &raw) == nil {
		var on bool
		p.enabled = json.Unmarshal(raw["enabled"], &on) == nil && on
		if v, ok := raw["cycle"]; ok {
			p.cycle = int(floatOr(v, 800))
		}
		for i, n := range pityNodes {
			if v, ok := raw[n.field]; ok {
				p.nodes[i] = int(floatOr(v, float64(p.nodes[i])))
			}
		}
		var rare []string
		if json.Unmarshal(raw["rare_rarities"], &rare) == nil && len(rare) > 0 {
			p.rare = rare
		}
	}
	p.cycle = max(p.cycle, slices.Max(p.nodes[:]))
	if p.cycle <= 0 {
		p.cycle = 800
	}
	return p
}

type pityPlan struct {
	field    string
	tier     int
	rareOnly bool
}

func (p pityConfig) plan(db *sql.DB, user int64) (*pityPlan, error) {
	if !p.enabled {
		return nil, nil
	}
	var count int64
	err := db.QueryRow("SELECT count FROM bite_pity WHERE userid=?", user).Scan(&count)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	number := int(count%int64(max(1, p.cycle))) + 1
	for i, n := range pityNodes {
		if p.nodes[i] != 0 && number == p.nodes[i] {
			return &pityPlan{n.field, n.tier, n.rareOnly}, nil
		}
	}
	return nil, nil
}

// ---- thresholds -----------------------------------------------------------

type weightLines struct {
	nameCN, rarity                  string
	valuable, trophy, super, record int64
}

func kgToGrams(d *decimal) int64 {
	if d == nil || d.Sign() == 0 {
		return 0
	}
	f, _ := d.Float64()
	return int64(math.RoundToEven(f * 1000))
}

func (t *biteTables) weightLines(e *economy, place, species string) (weightLines, bool) {
	if row, ok := e.fishPrice(place, species); ok {
		return weightLines{row.NameCN, row.Rarity, kgToGrams(row.Valuable), kgToGrams(row.Trophy),
			kgToGrams(row.Super), kgToGrams(row.Max)}, true
	}
	row, ok := t.thresholds[species]
	if !ok {
		return weightLines{}, false
	}
	return weightLines{row.NameCN, row.Rarity, 0, int64(row.Trophy), int64(row.Super), int64(row.Record)}, true
}

func gradeCode(e *economy, place, species string, weightG int64) int {
	row, known := e.fishPrice(place, species)
	tariff, local := e.Places[place][species]
	if !known && !local {
		return 0
	}
	value := func(name string, d *decimal) float64 {
		if v, ok := tariff.Thresholds[name]; ok {
			d = v
		}
		if d == nil {
			return 0
		}
		f, _ := d.Float64()
		return f
	}
	kg := max(0, float64(weightG)/1000)
	if s := value("super_kg", row.Super); s != 0 && kg >= s {
		return tierSuper
	}
	if s := value("trophy_kg", row.Trophy); s != 0 && kg >= s {
		return tierStar
	}
	if s := value("valuable_kg", row.Valuable); s != 0 && kg >= s {
		return tierValue
	}
	return tierUnder
}

// ---- the draw -------------------------------------------------------------

func weightedChoice(pool []weighted, r pyRandom) string {
	var items []weighted
	total := 0.0
	for _, w := range pool {
		if w.w > 0 {
			items = append(items, w)
			total += w.w
		}
	}
	if len(items) == 0 {
		return ""
	}
	pick := r.uniform() * total
	acc := 0.0
	for _, w := range items {
		acc += w.w
		if pick <= acc {
			return w.key
		}
	}
	return items[len(items)-1].key
}

func band(rarity map[string]json.RawMessage, name string, def [2]float64) (float64, float64) {
	var v []float64
	lo, hi := def[0], def[1]
	if raw, ok := rarity[name]; ok && json.Unmarshal(raw, &v) == nil && len(v) >= 2 {
		lo, hi = v[0], v[1]
	}
	if lo > hi {
		lo, hi = hi, lo
	}
	return lo, hi
}

func pickTier(rarity map[string]json.RawMessage, r pyRandom, starBonus, blueBonus float64) int {
	if raw, ok := rarity["force_tier"]; ok && string(raw) != "null" {
		if v, ok := jsonFloat(raw); ok {
			return max(tierUnder, min(tierSuper, int(v)))
		}
	}
	lo, hi := band(rarity, "under", [2]float64{0.05, 0.07})
	under := pyUniform(r, lo, hi)
	lo, hi = band(rarity, "star", [2]float64{0.01, 0.03})
	star := max(0, min(0.95, pyUniform(r, lo, hi)+max(0, starBonus)))
	lo, hi = band(rarity, "super_of_star", [2]float64{0.01, 0.03})
	super := star*pyUniform(r, lo, hi) + max(0, blueBonus)
	value := 1 - under - star - super
	if value < 0 {
		total := under + star + super
		if total <= 0 {
			return tierValue
		}
		under, star, super, value = under/total, star/total, super/total, 0
	}
	roll := r.uniform()
	switch {
	case roll < under:
		return tierUnder
	case roll < under+value:
		return tierValue
	case roll < under+value+star:
		return tierStar
	}
	return tierSuper
}

func weightRange(tier int, row weightLines, underMin float64) (int64, int64) {
	trophy, valuable, super, record := row.trophy, row.valuable, row.super, row.record
	if valuable == 0 {
		valuable = int64(float64(trophy) * 0.25)
	}
	if super == 0 && trophy != 0 {
		super = int64(float64(trophy) * 1.3)
	}
	if record == 0 && super != 0 {
		record = int64(float64(super) * 1.1)
	}
	var low, high int64
	switch tier {
	case tierUnder:
		low = max(1, int64(float64(trophy)*underMin))
		high = valuable
		if high == 0 {
			high = max(low+1, int64(float64(trophy)*0.25))
		}
		if high <= low {
			low = max(1, int64(float64(high)*0.3))
		}
	case tierValue:
		low, high = valuable, max(valuable+1, trophy)
	case tierStar:
		low, high = trophy, max(trophy+1, super)
	default:
		low, high = super, max(super+1, record)
	}
	if high <= low {
		high = low + 1
	}
	return low, high
}

func pyRoundInt(v float64) int64 { return int64(math.RoundToEven(v)) }

// pickFish ports biterandom.pick. With a bait policy (baitplan.pick) the
// pool and species come from the rig's baits; without one the pool is the
// map's configured species weights. Returns nil when no fish can be drawn.
// boostRare is biterandom._boost_rare_pool: rare species weigh more with the
// fishing category's progress.
func (t *biteTables) boostRare(e *economy, place string, pool []weighted, mult float64) []weighted {
	if mult <= 1 {
		return pool
	}
	out := make([]weighted, len(pool))
	for i, w := range pool {
		out[i] = w
		if row, _ := t.weightLines(e, place, w.key); row.rarity == "稀有" || row.rarity == "罕见" {
			out[i].w *= mult
		}
	}
	return out
}

func (t *biteTables) pickFish(e *economy, db *sql.DB, user int64, place string, r *weekRandom, policy *baitPolicy, ctx baitContext, bonus *skillBonus) (*biteFish, error) {
	conf, err := t.config(place)
	if err != nil || conf == nil {
		return nil, err
	}
	pity := t.pity()
	plan, err := pity.plan(db, user)
	if err != nil {
		plan = nil
	}
	pool := conf.weights
	if policy != nil {
		pool = nil
		for _, w := range policy.weights {
			if w.w > 0 {
				pool = append(pool, w)
			}
		}
	}
	if bonus != nil && policy == nil {
		// A bait policy was already weighted before its draw.
		pool = t.boostRare(e, place, pool, bonus.rareWeight)
	}
	species := ""
	if plan != nil {
		var filtered []weighted
		for _, w := range pool {
			row, _ := t.weightLines(e, place, w.key)
			if slices.Contains(pity.rare, row.rarity) == plan.rareOnly {
				filtered = append(filtered, w)
			}
		}
		if len(filtered) > 0 && len(filtered) != len(pool) {
			pool = filtered
			if policy != nil {
				// The pity node may force another species; it took one of
				// that species' baits instead.
				if species = weightedChoice(pool, r); species == "" {
					species = policy.species
				}
				if species != policy.species {
					policy.species = species
					policy.finish(ctx, r)
				}
			}
		}
	}
	if policy != nil {
		species = policy.species
	} else {
		species = weightedChoice(pool, r)
	}
	if species == "" {
		return nil, nil
	}
	row, ok := t.weightLines(e, place, species)
	if !ok || row.trophy == 0 {
		return nil, nil
	}
	tier := 0
	if plan != nil {
		tier = plan.tier
	} else {
		star, blue := 0.0, 0.0
		if bonus != nil {
			star = bonus.star
		}
		if policy != nil {
			star += policy.starBonus
			blue = policy.blueBonus
		}
		tier = pickTier(conf.rarity, r, star, blue)
	}
	if t.named {
		tier = tierSuper
	}
	low, high := weightRange(tier, row, conf.underMin)
	weight := max(1, pyRoundInt(pyUniform(r, float64(low), float64(high))))
	if bonus != nil {
		// Category progress and the catch skills make the fish bigger.
		weight = max(1, pyRoundInt(float64(weight)*bonus.size*bonus.catch))
	}
	if policy != nil && policy.penalty != 1 {
		// A bite on a wider bait group (not this batch's own bait) is smaller.
		weight = max(1, pyRoundInt(float64(weight)*policy.penalty))
	}
	length := max(conf.lengthMin, min(conf.lengthMax, conf.lengthCoef*pyPow(max(1e-6, float64(weight)/1000), 1.0/3.0)))
	ratio := conf.strength[0]
	if !math.IsNaN(conf.strength[1]) {
		ratio = pyUniform(r, conf.strength[0], conf.strength[1])
	}
	spec := conf.stamina
	ref := max(1, spec[1])
	if spec[1] == 0 {
		ref = 500
	}
	base := spec[0]
	if base == 0 {
		base = 1.5
	}
	b := map[string]float64{
		"odbiihjlfop": float64(weight) * ratio,
		"ehankclajep": max(0.5, min(conf.swimMax, length*conf.swimPerM)),
		"hlmajchojod": conf.freq,
		"lcejaaenejf": base * (1 + spec[2]*math.Log10(max(1, float64(weight)/ref))),
	}
	maps.Copy(b, conf.behaviour)
	for _, st := range conf.tiers {
		if st.maxG != nil && !(float64(weight) < *st.maxG) {
			continue
		}
		for _, e := range st.behaviour {
			var pair []float64
			if json.Unmarshal(e.raw, &pair) == nil && len(pair) >= 2 {
				b[e.key] = pyUniform(r, min(pair[0], pair[1]), max(pair[0], pair[1]))
			} else if v, ok := jsonFloat(e.raw); ok {
				b[e.key] = v
			}
		}
		if v, ok := b["ehankclajep"]; ok {
			b["ehankclajep"] = max(0.5, min(conf.swimMax, v))
		}
		break
	}
	maps.Copy(b, conf.override)
	if conf.fightBalance {
		if native := t.fight.plan(species, weight); native != nil {
			maps.Copy(b, native)
		}
	}
	b["odbiihjlfop"] = t.staminaPool(species, weight)
	if bonus != nil {
		b["odbiihjlfop"] *= bonus.strength // fish control lowers the stamina pool
	}
	b["oeflihacoij"] = initialStaminaRatio(species, weight)
	size := conf.biteSize
	if size == 0 {
		size = tier
	}
	f := &biteFish{Species: species, WeightG: weight, LengthM: length, FishSize: size, CatchSize: tier, Tier: tier,
		Behaviour: b, PhysicalG: weight, ValuableG: row.valuable, TrophyG: row.trophy, SuperG: row.super,
		RecordG: row.record, RigFactor: conf.rigFactor, NameCN: row.nameCN, Place: place,
		DistanceM: conf.distance, BaitOffset: conf.baitOffset}
	if p, ok := e.fishPrice(place, species); ok {
		code := int(p.rarityCode())
		f.Rarity = &code
	}
	if plan != nil {
		f.PityNode = plan.field
	}
	// The handler always replaces the model size with the settlement grade.
	grade := gradeCode(e, place, species, weight)
	if grade == 0 {
		grade = f.CatchSize
	}
	f.FishSize, f.CatchSize = grade, grade
	return f, nil
}
