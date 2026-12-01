package main

import (
	"crypto/sha1"
	_ "embed"
	"encoding/json"
	"fmt"
	"math/bits"
	"sort"
	"strings"
	"time"
)

// Match the integer seeding, random() and getrandbits() used by the baseline's random.Random.
type weekRandom struct {
	state [624]uint32
	index int
}

func newWeekRandom(seed uint64) *weekRandom {
	r := &weekRandom{index: 624}
	s := r.state[:]
	s[0] = 19650218
	for i := 1; i < 624; i++ {
		s[i] = 1812433253*(s[i-1]^(s[i-1]>>30)) + uint32(i)
	}
	keys := []uint32{uint32(seed)}
	if seed>>32 != 0 {
		keys = append(keys, uint32(seed>>32))
	}
	i, j := 1, 0
	for k := 0; k < 624; k++ {
		s[i] = (s[i] ^ ((s[i-1] ^ (s[i-1] >> 30)) * 1664525)) + keys[j] + uint32(j)
		i++
		j = (j + 1) % len(keys)
		if i == 624 {
			s[0] = s[623]
			i = 1
		}
	}
	for k := 0; k < 623; k++ {
		s[i] = (s[i] ^ ((s[i-1] ^ (s[i-1] >> 30)) * 1566083941)) - uint32(i)
		i++
		if i == 624 {
			s[0] = s[623]
			i = 1
		}
	}
	s[0] = 1 << 31
	return r
}
func (r *weekRandom) next() uint32 {
	if r.index == 624 {
		for i := 0; i < 624; i++ {
			v := r.state[i]&0x80000000 | r.state[(i+1)%624]&0x7fffffff
			r.state[i] = r.state[(i+397)%624] ^ (v >> 1)
			if v&1 != 0 {
				r.state[i] ^= 0x9908b0df
			}
		}
		r.index = 0
	}
	v := r.state[r.index]
	r.index++
	v ^= v >> 11
	v ^= (v << 7) & 0x9d2c5680
	v ^= (v << 15) & 0xefc60000
	return v ^ (v >> 18)
}
func (r *weekRandom) uniform() float64 {
	return (float64(r.next()>>5)*67108864 + float64(r.next()>>6)) / 9007199254740992
}
func (r *weekRandom) choice(n int) int {
	for {
		v := int(r.next() >> (32 - bits.Len(uint(n))))
		if v < n {
			return v
		}
	}
}

type baitOption struct {
	Name, Key string
	IDs       []string
}
type weeklyFish struct {
	ID, Name, Maps, Water string
	Sea                   bool
	Baits, Flavours       []baitOption
	Groups                []struct {
		Name  string
		Count int
	}
}
type weekCatalog struct {
	Hash       string
	Fish       []weeklyFish
	Lures, Sea map[string][]baitOption
}

//go:embed weekly_catalog.json
var weekData []byte
var beijing = time.FixedZone("UTC+8", 8*3600)

type baitRow struct{ Fish, Name, Maps, Water, Baits, Flavours, Lures, Star string }
type weeklyPlate struct {
	Week, Start, End string
	Rows             []baitRow
}

func (r *weekRandom) sample(pool []baitOption, count int, used map[string]int) []baitOption {
	p := append([]baitOption(nil), pool...)
	var out []baitOption
	for len(p) > 0 && len(out) < count {
		weights := make([]float64, len(p))
		total := 0.0
		for i, e := range p {
			n := 1 + used[e.Key]
			weights[i] = 1 / float64(n*n)
			total += weights[i]
		}
		roll := r.uniform() * total
		sum := 0.0
		selected := len(p) - 1
		for i, w := range weights {
			sum += w
			if roll <= sum {
				selected = i
				break
			}
		}
		e := p[selected]
		out = append(out, e)
		used[e.Key]++
		p = append(p[:selected], p[selected+1:]...)
	}
	return out
}
func generatePlate(day time.Time, cat *weekCatalog) weeklyPlate {
	t := day.In(beijing)
	start := time.Date(t.Year(), t.Month(), t.Day()-(int(t.Weekday())+6)%7, 0, 0, 0, 0, beijing)
	y, w := start.ISOWeek()
	p := weeklyPlate{Week: fmt.Sprintf("%04d-W%02d", y, w), Start: start.Format("2006-01-02"), End: start.AddDate(0, 0, 7).Format("2006-01-02")}
	digest := sha1.Sum([]byte(start.Format(time.RFC3339) + "|" + cat.Hash + "|bait-plan-v1"))
	var seed uint64
	for _, v := range digest[:6] {
		seed = seed<<8 | uint64(v)
	}
	r := newWeekRandom(seed)
	uses := [4]map[string]int{{}, {}, {}, {}}
	for _, f := range cat.Fish {
		row := baitRow{Fish: f.ID, Name: f.Name, Maps: f.Maps, Water: f.Water}
		var stars []struct{ key, name string }
		for i, pool := range [][]baitOption{f.Baits, f.Flavours} {
			labels := []string{}
			for _, e := range r.sample(pool, 3-i, uses[i]) {
				labels = append(labels, e.Name)
				for _, id := range e.IDs {
					stars = append(stars, struct{ key, name string }{fmt.Sprintf("%d/%s", i, id), e.Name + " · " + id})
				}
			}
			if i == 0 {
				row.Baits = strings.Join(labels, "、")
			} else {
				row.Flavours = strings.Join(labels, "、")
			}
		}
		var lures []string
		for _, g := range f.Groups {
			pool, used := cat.Lures[g.Name], uses[2]
			if f.Sea {
				pool, used = cat.Sea[g.Name], uses[3]
			}
			for _, e := range r.sample(pool, max(1, g.Count), used) {
				lures = append(lures, g.Name+" / "+e.Name)
			}
		}
		row.Lures = strings.Join(lures, "、")
		if !f.Sea && len(stars) > 0 {
			sort.SliceStable(stars, func(i, j int) bool { return stars[i].key < stars[j].key })
			row.Star = stars[r.choice(len(stars))].name
		}
		p.Rows = append(p.Rows, row)
	}
	return p
}
func loadWeekly() (*weekCatalog, error) {
	var c weekCatalog
	err := json.Unmarshal(weekData, &c)
	return &c, err
}
