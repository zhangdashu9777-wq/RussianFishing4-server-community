package main

import (
	"crypto/sha1"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"
)

// Bait plan (rf4server/baitplan.py): every week each species gets three
// baits, two floor flavours and its lure families; a rig's baits, water
// layer and animation then decide which species of the map can bite.

const (
	baitsPerFish        = 3
	flavoursPerFish     = 2
	starDelayMin        = 30.0
	starDelayMax        = 90.0
	starBaitBonus       = 0.001
	probabilityOut      = 0.5
	directBaitBonus     = 70.0
	unknownBobberDepth  = 3.0
	unknownWaterDepth   = 10.0
	seaNoActionChance   = 0.15
	seaMinFishDepth     = 5.0
	fallbackPenaltyLure = 0.9
	fallbackPenaltySea  = 0.8

	animLittleJerk    = 65536
	animMediumJerk    = 131072
	animBottomMotion  = 4194304
	animJigStep       = 128
	animActions       = animLittleJerk | animMediumJerk | animJigStep
	animSeaAction     = animActions | animBottomMotion
	animLureMoving    = 1024 | 32768 | animTrolling | 8192 | 64 | animJigStep
	animLureAction    = 1 | 4 | 16 | 32 | 256 | animJigStep | animLittleJerk | animMediumJerk
	animLureAny       = animLureMoving | animLureAction | 2
	modeUnrestricted  = "不限制"
	fallbackKindGroup = "group"
)

// pyTruthy decodes any JSON value by Python truthiness.
type pyTruthy bool

func (t *pyTruthy) UnmarshalJSON(b []byte) error {
	s := strings.TrimSpace(string(b))
	*t = pyTruthy(!(s == "null" || s == "false" || s == `""` || s == "[]" || s == "{}" || s == "0" || s == "0.0"))
	return nil
}

// nullFloat is float(value or 0).
type nullFloat float64

func (f *nullFloat) UnmarshalJSON(b []byte) error {
	v, _ := jsonFloat(b)
	*f = nullFloat(v)
	return nil
}

type catNamed struct {
	Name string
	IDs  []string `json:"system_ids"`
}
type catWater struct {
	Kind         string
	SurfaceM     nullFloat `json:"surface_m"`
	BottomM      nullFloat `json:"bottom_m"`
	MinM         nullFloat `json:"min_m"`
	MaxM         nullFloat `json:"max_m"`
	BottomMotion pyTruthy  `json:"bottom_motion"`
}
type catFish struct {
	Sea             pyTruthy
	Water           catWater
	Baits, Flavours []catNamed
	Groups          []struct {
		Name  string
		Count nullFloat
	} `json:"lure_groups"`
}
type catFamily struct {
	FamilyID string   `json:"family_id"`
	InStore  pyTruthy `json:"in_store"`
	Sellable pyTruthy
}
type catLureItem struct {
	FamilyID    string `json:"family_id"`
	Group, Form *string
}
type catMap struct {
	Fish         []string
	Probability  map[string]struct{ Weight nullFloat }
	IsSea        pyTruthy `json:"is_sea"`
	Unrestricted pyTruthy
}
type baitCatalog struct {
	Hash          *string `json:"content_hash"`
	Fish          map[string]catFish
	LureFamilies  map[string][]catFamily           `json:"lure_families"`
	SeaFamilies   map[string][]catFamily           `json:"sea_families"`
	FlavourByItem map[string]struct{ Name string } `json:"flavour_by_item"`
	BaitItems     map[string]struct {
		NameZh string `json:"name_zh"`
	} `json:"bait_items"`
	LureItems map[string]catLureItem `json:"lure_items"`
	Maps      map[string]catMap

	plate map[string]bool // every lure group named by a species
	plans map[string]*baitPlan
}

type planLure struct{ group, family string }
type planFish struct {
	sea             bool
	water           catWater
	baits, flavours []catNamed
	lures           []planLure
	star            string
}
type baitPlan struct{ fish map[string]*planFish }

// The catalog is re-read when data/bait_catalog.json changes.
type baitData struct {
	dir   string
	mu    sync.Mutex
	stamp fileStamp
	cur   *baitCatalog
}

func (d *baitData) load() (*baitCatalog, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	fi, err := os.Stat(filepath.Join(d.dir, "bait_catalog.json"))
	if err != nil {
		return nil, err
	}
	stamp := fileStamp{"bait_catalog.json", fi.Size(), fi.ModTime().UnixNano()}
	if d.cur != nil && d.stamp == stamp {
		return d.cur, nil
	}
	c := &baitCatalog{}
	if err = readJSON(d.dir, "bait_catalog.json", c); err != nil {
		return nil, err
	}
	c.plate = map[string]bool{}
	for _, f := range c.Fish {
		for _, g := range f.Groups {
			if g.Name != "" {
				c.plate[g.Name] = true
			}
		}
	}
	c.plans = map[string]*baitPlan{}
	d.cur, d.stamp = c, stamp
	return c, nil
}

// plan is baitplan.load_plan: the batch of the Beijing week containing now.
func (c *baitCatalog) plan(now time.Time) *baitPlan {
	t := now.In(beijing)
	start := time.Date(t.Year(), t.Month(), t.Day()-(int(t.Weekday())+6)%7, 0, 0, 0, 0, beijing)
	key := start.Format(time.RFC3339)
	if p := c.plans[key]; p != nil {
		return p
	}
	hash := ""
	if c.Hash != nil {
		hash = *c.Hash
	}
	digest := sha1.Sum([]byte(key + "|" + hash + "|bait-plan-v1"))
	var seed uint64
	for _, v := range digest[:6] {
		seed = seed<<8 | uint64(v)
	}
	p := c.build(newWeekRandom(seed))
	c.plans = map[string]*baitPlan{key: p}
	return p
}

// pickIndices is _sample_names: up to count distinct entries, each weighted
// 1/(1+uses)^2 so species spread over the shared pool.
func (r *weekRandom) pickIndices(keys []string, count int, used map[string]int) []int {
	pool := make([]int, len(keys))
	for i := range pool {
		pool[i] = i
	}
	var out []int
	for len(pool) > 0 && len(out) < count {
		weights := make([]float64, len(pool))
		for i, k := range pool {
			n := 1 + used[keys[k]]
			weights[i] = 1 / float64(n*n)
		}
		roll := r.uniform() * pySum(weights)
		selected, acc := len(pool)-1, 0.0
		for i, w := range weights {
			acc += w
			if roll <= acc {
				selected = i
				break
			}
		}
		k := pool[selected]
		out = append(out, k)
		used[keys[k]]++
		pool = slices.Delete(pool, selected, selected+1)
	}
	return out
}

func preferSellable(entries []catFamily) []catFamily {
	var out []catFamily
	for _, e := range entries {
		if e.InStore || e.Sellable {
			out = append(out, e)
		}
	}
	if len(out) >= 1 {
		return out
	}
	return entries
}

// build is baitplan.build_plan.
func (c *baitCatalog) build(r *weekRandom) *baitPlan {
	p := &baitPlan{fish: map[string]*planFish{}}
	used := [4]map[string]int{{}, {}, {}, {}}
	for _, species := range sortedKeys(c.Fish) {
		info := c.Fish[species]
		f := &planFish{sea: bool(info.Sea), water: info.Water}
		for n, list := range [][]catNamed{info.Baits, info.Flavours} {
			names := make([]string, len(list))
			ids := map[string][]string{}
			for i, b := range list {
				names[i] = b.Name
				ids[b.Name] = b.IDs
			}
			var out []catNamed
			for _, k := range r.pickIndices(names, baitsPerFish-n, used[n]) {
				out = append(out, catNamed{names[k], ids[names[k]]})
			}
			if n == 0 {
				f.baits = out
			} else {
				f.flavours = out
			}
		}
		pickGroup := func(group string, families []catFamily, count int, u map[string]int) {
			pool := preferSellable(families)
			keys := make([]string, len(pool))
			for i, e := range pool {
				keys[i] = e.FamilyID
			}
			for _, k := range r.pickIndices(keys, count, u) {
				f.lures = append(f.lures, planLure{group, keys[k]})
			}
		}
		if info.Sea {
			forms := map[string]int{}
			for _, g := range info.Groups {
				forms[g.Name] = pyCount(g.Count)
			}
			for _, form := range sortedKeys(forms) {
				pickGroup(form, c.SeaFamilies[form], forms[form], used[3])
			}
		} else {
			for _, g := range info.Groups {
				pickGroup(g.Name, c.LureFamilies[g.Name], pyCount(g.Count), used[2])
			}
			type cand struct{ kind, sid string }
			var cands []cand
			for n, list := range [][]catNamed{f.baits, f.flavours} {
				for _, b := range list {
					for _, sid := range b.IDs {
						cands = append(cands, cand{[]string{"bait", "flavour"}[n], sid})
					}
				}
			}
			if len(cands) > 0 {
				sort.SliceStable(cands, func(i, j int) bool {
					if cands[i].kind != cands[j].kind {
						return cands[i].kind < cands[j].kind
					}
					return cands[i].sid < cands[j].sid
				})
				f.star = cands[r.choice(len(cands))].sid
			}
		}
		p.fish[species] = f
	}
	return p
}

func pyCount(v nullFloat) int {
	if v == 0 {
		return 1
	}
	return int(v)
}

// pySum is Python 3.12+ float sum() (Neumaier compensated).
func pySum(values []float64) float64 {
	f, comp := 0.0, 0.0
	for _, x := range values {
		t := f + x
		if math.Abs(f) >= math.Abs(x) {
			comp += (f - t) + x
		} else {
			comp += (x - t) + f
		}
		f = t
	}
	if comp != 0 && !math.IsInf(comp, 0) && !math.IsNaN(comp) {
		f += comp
	}
	return f
}

// ---- runtime --------------------------------------------------------------

type baitFood struct {
	id                       string
	guid, hook               []byte
	slot, cls, arm, hookSlot int
}

// baitContext is handlers._bait_context. Nil pointers are values the
// current cast has not reported yet.
type baitContext struct {
	rigType, mount                int
	foods                         []baitFood
	main                          int
	depth, baitDepth, bobberDepth *float64
	anim, lureAnim                *int
	seaOK, noActionOK             bool
}

func (c baitContext) fingerprint() string {
	var rows []string
	for _, f := range c.foods {
		rows = append(rows, fmt.Sprintf("%s|%d|%s", f.id, f.slot, hex.EncodeToString(f.hook)))
	}
	sort.Strings(rows)
	return fmt.Sprintf("%d/%d/%s", c.rigType, c.mount, strings.Join(rows, ","))
}

// stateKey is _bite_state_key: a sea cast is re-judged when the bait depth
// (metres), the sea animation or the rig changes.
func (c baitContext) stateKey() string {
	depth := "-"
	if c.baitDepth != nil && !math.IsInf(*c.baitDepth, 0) && !math.IsNaN(*c.baitDepth) {
		depth = fmt.Sprint(math.RoundToEven(*c.baitDepth))
	}
	anim := 0
	if c.anim != nil {
		anim = *c.anim
	}
	return fmt.Sprintf("%s/%d/%s", depth, anim&animSeaAction, c.fingerprint())
}

type baitFallback struct {
	kind, value string
	penalty     float64
}

// baitPolicy is the result of baitplan.distribution and pick.
type baitPolicy struct {
	weights      []weighted
	hits         map[string][]int
	fallbacks    map[string]baitFallback
	stars        map[string]string
	mode, reason string
	lureNeed     string
	waitDepth    bool
	waitAction   bool
	observe      bool

	species              string
	caught               int
	onStar               bool
	penalty, delay       float64
	starBonus, blueBonus float64
}

func (l lureRules) need(ctx baitContext, c *baitCatalog) string {
	if !l.enabled || rigStyle(ctx.rigType) != styleLure {
		return ""
	}
	i := ctx.main
	if i < 0 && len(ctx.foods) > 0 {
		i = 0
	}
	if i < 0 || ctx.foods[i].cls != 17 {
		return ""
	}
	group := ""
	if g := c.LureItems[ctx.foods[i].id].Group; g != nil {
		group = *g
	}
	if v, ok := l.groups[group]; ok && group != "" {
		return v
	}
	return l.defaultNeed
}

func lureStateOK(need string, mask int) bool {
	switch need {
	case "":
		return true
	case "moving":
		return mask&animLureMoving != 0
	case "action":
		return mask&animLureAction != 0
	}
	return mask&animLureAny != 0
}

func waterPass(info *planFish, ctx baitContext, mode string) bool {
	if info.water.Kind != "fresh" || mode == styleLure {
		return true
	}
	switch mode {
	case styleFloat:
		depth := unknownBobberDepth
		if ctx.bobberDepth != nil {
			depth = *ctx.bobberDepth
		} else if ctx.baitDepth != nil {
			depth = *ctx.baitDepth
		}
		return depth+1e-6 >= float64(info.water.SurfaceM)
	case styleBottom:
		depth := unknownWaterDepth
		if ctx.depth != nil {
			depth = *ctx.depth
		}
		return depth+1e-6 >= float64(info.water.BottomM)
	}
	return true
}

func seaDepthOK(info *planFish, ctx baitContext) bool {
	if info.water.Kind != "sea" {
		return true
	}
	if ctx.baitDepth == nil {
		return false
	}
	d := *ctx.baitDepth
	return float64(info.water.MinM)-1e-6 <= d && d <= float64(info.water.MaxM)+1e-6
}

func (c *baitCatalog) baitName(sid string) string    { return c.BaitItems[sid].NameZh }
func (c *baitCatalog) flavourName(sid string) string { return c.FlavourByItem[sid].Name }

func namedHas(list []catNamed, name string) bool {
	return name != "" && slices.ContainsFunc(list, func(b catNamed) bool { return b.Name == name })
}

func (c *baitCatalog) lureMatch(info *planFish, sid string) bool {
	family := c.LureItems[sid].FamilyID
	return family != "" && slices.ContainsFunc(info.lures, func(l planLure) bool { return l.family == family })
}

// matchFood is _match_food: this bait is on the species' list of the batch.
func (c *baitCatalog) matchFood(info *planFish, food baitFood, mode string) bool {
	if food.id == "" {
		return false
	}
	if info.sea {
		if food.cls == 17 {
			return c.lureMatch(info, food.id)
		}
		return namedHas(info.baits, c.baitName(food.id))
	}
	if mode == styleLure || food.cls == 17 {
		return c.lureMatch(info, food.id)
	}
	return namedHas(info.baits, c.baitName(food.id)) || namedHas(info.flavours, c.flavourName(food.id))
}

func groupHas(info catFish, name string) bool {
	return name != "" && slices.ContainsFunc(info.Groups, func(g struct {
		Name  string
		Count nullFloat
	}) bool {
		return g.Name == name
	})
}

func strOr(p *string) string {
	if p == nil {
		return ""
	}
	return *p
}

// matchPlateAny is _match_plate_any for the tutorial and penalty maps.
func (c *baitCatalog) matchPlateAny(info catFish, food baitFood) bool {
	if food.id == "" {
		return false
	}
	if food.cls == 17 {
		item := c.LureItems[food.id]
		return groupHas(info, strOr(item.Group)) || groupHas(info, strOr(item.Form))
	}
	return namedHas(info.Baits, c.baitName(food.id)) || namedHas(info.Flavours, c.flavourName(food.id))
}

func (c *baitCatalog) fallbackMatch(species, kind, value string) bool {
	info := c.Fish[species]
	switch kind {
	case "flavour":
		return namedHas(info.Flavours, value)
	case "bait":
		return namedHas(info.Baits, value)
	}
	return groupHas(info, value)
}

func (c *baitCatalog) fallbackEntries(food baitFood, mode string) []baitFallback {
	if food.id == "" {
		return nil
	}
	if food.cls == 17 {
		item := c.LureItems[food.id]
		name, penalty := strOr(item.Group), fallbackPenaltyLure
		if mode == styleSea {
			name, penalty = strOr(item.Form), fallbackPenaltySea
		}
		if name != "" && c.plate[name] {
			return []baitFallback{{fallbackKindGroup, name, penalty}}
		}
		return nil
	}
	if name := c.flavourName(food.id); name != "" {
		return []baitFallback{{"flavour", name, fallbackPenaltyLure}}
	}
	return nil
}

func (c *baitCatalog) supplementEntries(food baitFood, mode string) []baitFallback {
	if food.id == "" {
		return nil
	}
	if food.cls == 17 {
		item := c.LureItems[food.id]
		name := strOr(item.Group)
		if mode == styleSea {
			name = strOr(item.Form)
		}
		if name != "" {
			return []baitFallback{{kind: fallbackKindGroup, value: name}}
		}
		return nil
	}
	if name := c.flavourName(food.id); name != "" {
		return []baitFallback{{kind: "flavour", value: name}}
	}
	if name := c.baitName(food.id); name != "" {
		return []baitFallback{{kind: "bait", value: name}}
	}
	return nil
}

func (c *baitCatalog) probabilityWeights(place string, species []string) map[string]float64 {
	table := c.Maps[place].Probability
	known := map[string]float64{}
	var values []float64
	for _, sid := range species {
		known[sid] = float64(table[sid].Weight)
		if known[sid] > 0 {
			values = append(values, known[sid])
		}
	}
	fallback := 1.0
	if len(values) > 0 {
		sort.Float64s(values)
		fallback = max(1e-9, values[len(values)/2]*probabilityOut)
	}
	out := map[string]float64{}
	for _, sid := range species {
		if known[sid] > 0 {
			out[sid] = known[sid]
		} else {
			out[sid] = fallback
		}
	}
	return out
}

// distribution is baitplan.distribution: which species of the map this rig
// can catch now, or why the cast waits.
func (c *baitCatalog) distribution(place string, ctx baitContext, l lureRules, now time.Time) *baitPolicy {
	p := &baitPolicy{caught: -1, penalty: 1, reason: "ok"}
	plan := c.plan(now)
	if len(ctx.foods) == 0 {
		p.reason = "no bait on rig"
		return p
	}
	info, ok := c.Maps[place]
	if !ok {
		p.reason = "unknown place"
		return p
	}
	mode := rigStyle(ctx.rigType)
	unrestricted := bool(info.Unrestricted)
	switch {
	case unrestricted:
		mode = modeUnrestricted
	case bool(info.IsSea):
		if mode != styleSea {
			p.reason = "sea requires a marine rig"
			return p
		}
	case mode == styleSea:
		mode = styleLure
	}
	p.mode = mode
	anim := 0
	if ctx.anim != nil {
		anim = *ctx.anim
	}
	hasAction, hasBottom := false, false
	if mode == styleSea {
		if ctx.baitDepth == nil || *ctx.baitDepth < seaMinFishDepth {
			p.waitDepth, p.reason = true, "海图等待 14/7 饵深"
			return p
		}
		hasAction, hasBottom = anim&animActions != 0, anim&animBottomMotion != 0
		if !hasAction && !hasBottom && !ctx.seaOK {
			p.waitAction, p.reason = true, "海图等待抽停/Jig梯阶/底层运动"
			return p
		}
	}
	var mapFish []string
	for _, sid := range info.Fish {
		if plan.fish[sid] != nil {
			mapFish = append(mapFish, sid)
		}
	}
	base := c.probabilityWeights(place, mapFish)
	type fbFood struct {
		food int
		baitFallback
	}
	var fallbackFoods []fbFood
	if !unrestricted {
		for i, food := range ctx.foods {
			for _, e := range c.fallbackEntries(food, mode) {
				fallbackFoods = append(fallbackFoods, fbFood{i, e})
			}
		}
	}
	seaGate := func(f *planFish) bool {
		if !seaDepthOK(f, ctx) {
			return false
		}
		if f.water.BottomMotion {
			return hasBottom
		}
		return hasAction || hasBottom || ctx.seaOK
	}
	collect := func(fallbackStage bool) {
		p.weights, p.hits, p.stars, p.fallbacks = nil, map[string][]int{}, map[string]string{}, map[string]baitFallback{}
		for _, species := range mapFish {
			f := plan.fish[species]
			if !unrestricted && f.sea != bool(info.IsSea) {
				continue
			}
			var matched []int
			var fallback *baitFallback
			switch {
			case unrestricted:
				for i, food := range ctx.foods {
					if c.matchPlateAny(c.Fish[species], food) {
						matched = append(matched, i)
					}
				}
			case fallbackStage:
				for _, e := range fallbackFoods {
					if c.fallbackMatch(species, e.kind, e.value) {
						matched = append(matched, e.food)
						if fallback == nil {
							fb := e.baitFallback
							fallback = &fb
						}
					}
				}
			default:
				for i, food := range ctx.foods {
					if c.matchFood(f, food, mode) {
						matched = append(matched, i)
					}
				}
			}
			if len(matched) == 0 {
				continue
			}
			if !unrestricted {
				if mode == styleSea {
					if !seaGate(f) {
						continue
					}
				} else if !waterPass(f, ctx, mode) {
					continue
				}
			}
			p.hits[species] = matched
			p.weights = append(p.weights, weighted{species, base[species]})
			if fallback != nil {
				p.fallbacks[species] = *fallback
			}
			if f.star != "" {
				p.stars[species] = f.star
			}
		}
	}
	collect(false)
	if len(p.weights) == 0 && !unrestricted {
		collect(true)
	} else if !unrestricted {
		// Direct matches outweigh the supplement drawn from the baits'
		// wider groups, which keeps the probability table's proportions.
		var order []string
		added := map[string][]int{}
		for i, food := range ctx.foods {
			for _, e := range c.supplementEntries(food, mode) {
				for _, species := range mapFish {
					f := plan.fish[species]
					if f.sea != bool(info.IsSea) || !c.fallbackMatch(species, e.kind, e.value) {
						continue
					}
					if mode == styleSea {
						if !seaGate(f) {
							continue
						}
					} else if mode != styleLure && !waterPass(f, ctx, mode) {
						continue
					}
					if _, ok := added[species]; !ok {
						order = append(order, species)
					}
					if !slices.Contains(added[species], i) {
						added[species] = append(added[species], i)
					}
				}
			}
		}
		for i := range p.weights {
			p.weights[i].w *= directBaitBonus
		}
		for _, species := range order {
			if _, ok := p.hits[species]; ok {
				continue
			}
			p.weights = append(p.weights, weighted{species, base[species]})
			p.hits[species] = added[species]
		}
	}
	if len(p.weights) == 0 {
		p.observe, p.reason = mode == styleSea, "这些饵在这张图钓不到鱼"
		return p
	}
	if mode == styleLure {
		need := l.need(ctx, c)
		mask := anim
		if ctx.lureAnim != nil {
			mask = *ctx.lureAnim
		}
		if need != "" && !lureStateOK(need, mask) {
			lucky := slices.Contains(l.noStateNeeds, need) && l.noState > 0 && ctx.noActionOK
			if !lucky {
				p.weights, p.waitAction, p.lureNeed, p.reason = nil, true, need, "路亚等待状态"
				return p
			}
		}
	}
	return p
}

// baitEnv is what the rod's 14/7 reports contribute to a bait context.
type baitEnv struct {
	fresh, baitKnown  bool
	depth, baitDepth  float64
	anim              *int
	recentMask        int
	maskAt, now       time.Time
	memory            float64
	seaOK, noActionOK bool
}

func (f *fishing) env(st *rodBite, memory float64) baitEnv {
	return baitEnv{fresh: st.fresh, baitKnown: st.baitKnown, depth: st.depth, baitDepth: st.baitDepth, anim: st.qualAnim,
		recentMask: st.recentMask, maskAt: st.maskAt, now: f.now(), memory: memory, seaOK: st.seaOK, noActionOK: st.noActionOK}
}

// baitContext is handlers._bait_context: the rig's visible baits with the
// hook each one hangs on, and this cast's water and animation reports.
func (s *service) baitContext(user int64, rod []byte, env baitEnv) (baitContext, error) {
	ctx := baitContext{main: -1}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return ctx, err
	}
	defer tx.Rollback()
	rules := s.catalog.castRules()
	r := castReader{tx, user, &rules, s.accounts.classes}
	item, err := r.item(rod)
	if err != nil {
		return ctx, err
	}
	rig, err := r.rig(rod, item)
	if err != nil {
		return ctx, err
	}
	items, err := s.readBackpack(tx, user, false)
	if err != nil {
		return ctx, err
	}
	index := packIndex(items)
	ctx.rigType = rig.kind
	hooks := map[int][]byte{}
	for _, c := range rig.comps {
		if c.class == 12 {
			hooks[c.slot] = c.id
		}
	}
	fallback, fallbackReady := hooks[250], hooks[250] != nil
	for _, c := range rig.comps {
		if c.class != 17 && c.class != 27 {
			continue
		}
		i, ok := index[string(c.id)]
		if !ok || i.tpl == nil || strings.HasPrefix(i.tpl.ID, "jhead_") || c.class == 27 && itemUnits(i) <= 0 ||
			!rules.visible(rig.kind, c.slot) {
			continue
		}
		arm, hookSlot := 0, 250
		switch {
		case c.slot >= 1001 && c.slot <= 1012:
			arm = (c.slot-1001)/4 + 1
			hookSlot = 1001 + (arm-1)*4
		case c.slot >= 250 && c.slot <= 252:
			hookSlot = c.slot
		}
		hook := hooks[hookSlot]
		if c.class == 17 && hook == nil {
			if hook, err = r.lureHook(c.id); err != nil {
				return ctx, err
			}
		}
		if hook == nil {
			if !fallbackReady {
				if fallback, err = r.hook(rig); err != nil {
					return ctx, err
				}
				fallbackReady = true
			}
			hook = fallback
		}
		if hook != nil {
			ctx.foods = append(ctx.foods, baitFood{id: i.tpl.ID, guid: c.id, slot: c.slot, cls: c.class, arm: arm, hookSlot: hookSlot, hook: hook})
		}
	}
	for i, f := range ctx.foods {
		if f.slot == 300 {
			ctx.main = i
			break
		}
	}
	if ctx.main < 0 {
		for i, f := range ctx.foods {
			if f.arm == 0 {
				ctx.main = i
				break
			}
		}
	}
	var extra string
	if err = tx.QueryRow("SELECT extra FROM rod_rigs WHERE userid=? AND rod_guid=?", user, rod).Scan(&extra); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return ctx, err
	}
	var saved struct {
		Mount    int
		Settings map[string]float64
	}
	_ = json.Unmarshal([]byte(extra), &saved)
	ctx.mount = saved.Mount
	if ctx.mount == 0 {
		ctx.mount = int(s.catalog.backpack.Mounts[rig.kind].Default)
	}
	if cm, ok := saved.Settings["cjdcmkigbce"]; ok {
		v := cm / 100
		ctx.bobberDepth = &v
	}
	if env.fresh {
		if env.depth > 0 {
			ctx.depth = &env.depth
		}
		if env.baitKnown {
			ctx.baitDepth = &env.baitDepth
		}
		ctx.anim = env.anim
		mask := env.recentMask
		if mask != 0 && (env.maskAt.IsZero() || env.now.Sub(env.maskAt).Seconds() > env.memory) {
			mask = 0
		}
		ctx.lureAnim = &mask
	}
	ctx.seaOK, ctx.noActionOK = env.seaOK, env.noActionOK
	return ctx, tx.Commit()
}

// pick is baitplan.pick: one species by weight, then which bait it took.
func (c *baitCatalog) pick(place string, ctx baitContext, l lureRules, now time.Time, r *weekRandom, transform func([]weighted) []weighted) *baitPolicy {
	p := c.distribution(place, ctx, l, now)
	if len(p.weights) == 0 {
		return p
	}
	if transform != nil {
		// Skill bonuses weigh only the species of this pool.
		p.weights = transform(p.weights)
	}
	values := make([]float64, len(p.weights))
	for i, w := range p.weights {
		values[i] = w.w
	}
	roll := r.uniform() * pySum(values)
	p.species = p.weights[len(p.weights)-1].key
	for _, w := range p.weights {
		roll -= w.w
		if roll <= 0 {
			p.species = w.key
			break
		}
	}
	p.finish(ctx, r)
	return p
}

// finish is _finish_pick: a species biting its own star bait waits 30-90 s
// and gets the star bonuses; a fallback bite loses weight.
func (p *baitPolicy) finish(ctx baitContext, r *weekRandom) {
	p.caught, p.onStar = -1, false
	if matched := p.hits[p.species]; len(matched) > 0 {
		p.caught = matched[r.choice(len(matched))]
	}
	star := p.stars[p.species]
	p.onStar = star != "" && p.caught >= 0 && ctx.foods[p.caught].id == star
	p.penalty = 1
	if fb, ok := p.fallbacks[p.species]; ok && fb.penalty != 0 {
		p.penalty = fb.penalty
	}
	p.delay, p.starBonus, p.blueBonus = 0, 0, 0
	if p.onStar {
		p.delay = pyUniform(r, starDelayMin, starDelayMax)
		p.starBonus, p.blueBonus = starBaitBonus, starBaitBonus
	}
}
