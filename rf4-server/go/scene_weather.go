package main

import (
	"crypto/md5"
	"encoding/binary"
	"fmt"
	"math"
	"math/bits"
	"strings"
	"time"
)

// The baseline seeds CPython's MT19937 with the first 64 bits of MD5.
// Weather must be identical for all clients and independent of request order.
type weatherRandom struct {
	state [624]uint32
	at    int
}

func newWeatherRandom(parts ...any) *weatherRandom {
	words := make([]string, len(parts))
	for i, v := range parts {
		words[i] = fmt.Sprint(v)
	}
	digest := md5.Sum([]byte(strings.Join(words, "|")))
	seed := binary.BigEndian.Uint64(digest[:8])
	keys := []uint32{uint32(seed)}
	if seed>>32 != 0 {
		keys = append(keys, uint32(seed>>32))
	}
	r := &weatherRandom{at: 624}
	s := &r.state
	s[0] = 19650218
	for i := 1; i < 624; i++ {
		x := s[i-1]
		s[i] = 1812433253*(x^(x>>30)) + uint32(i)
	}
	i, j := 1, 0
	for k := 0; k < 624; k++ {
		x := s[i-1]
		s[i] = (s[i] ^ ((x ^ (x >> 30)) * 1664525)) + keys[j] + uint32(j)
		i++
		if i == 624 {
			s[0] = s[623]
			i = 1
		}
		j = (j + 1) % len(keys)
	}
	for k := 0; k < 623; k++ {
		x := s[i-1]
		s[i] = (s[i] ^ ((x ^ (x >> 30)) * 1566083941)) - uint32(i)
		i++
		if i == 624 {
			s[0] = s[623]
			i = 1
		}
	}
	s[0] = 1 << 31
	return r
}
func (r *weatherRandom) word() uint32 {
	if r.at == 624 {
		for i := range r.state {
			x := r.state[i]&0x80000000 | r.state[(i+1)%624]&0x7fffffff
			r.state[i] = r.state[(i+397)%624] ^ x>>1
			if x&1 != 0 {
				r.state[i] ^= 0x9908b0df
			}
		}
		r.at = 0
	}
	x := r.state[r.at]
	r.at++
	x ^= x >> 11
	x ^= x << 7 & 0x9d2c5680
	x ^= x << 15 & 0xefc60000
	return x ^ (x >> 18)
}
func (r *weatherRandom) unit() float64 {
	return (float64(r.word()>>5)*67108864 + float64(r.word()>>6)) / 9007199254740992
}
func (r *weatherRandom) uniform(lo, hi float64) float64 { return lo + (hi-lo)*r.unit() }
func (r *weatherRandom) choose(n int) int {
	for {
		v := int(r.word() >> (32 - bits.Len(uint(n))))
		if v < n {
			return v
		}
	}
}

type bounds [2]float64

func (b bounds) sample(r *weatherRandom) float64 {
	if b[1] <= b[0] {
		return b[0]
	}
	return r.uniform(b[0], b[1])
}

type weatherProfile struct {
	Icon                      byte
	Cloud, Rain, Thunder, Fog bounds
}
type windRule struct {
	Typical, Storm, Range bounds
	Jitter                float64
	Chance                float64 `json:"extreme_chance"`
	Strict                bool    `json:"strict_band"`
}
type weatherRules struct {
	Seed   int
	Cycles map[string]struct{ Normal, Rising, Falling [2]int } `json:"water_cycles"`
	Water  struct{ Normal, Rising, Falling byte }              `json:"water_temperature"`
	Wind   map[string]windRule                                 `json:"wind_overrides"`
	Daily  struct {
		Air      float64   `json:"air_jitter"`
		Wind     bounds    `json:"wind_factor"`
		Types    []string  `json:"weather_types"`
		Weights  []float64 `json:"weather_weights"`
		Profiles map[string]weatherProfile
		Thunder  struct {
			Min float64 `json:"min_mps"`
			Max float64 `json:"max_mps"`
		} `json:"thunder_wind"`
	}
	Hourly struct {
		Air float64 `json:"air_jitter"`
	}
}
type dailyWeather struct {
	profile                  weatherProfile
	water, dir               byte
	tempOffset, wind, jitter float64
	limit                    bounds
}

const weatherAnchorDay = 98767

var weatherAnchor = time.Date(2026, 11, 6, 7, 0, 0, 0, time.UTC)

func worldDay(now time.Time) int {
	return weatherAnchorDay + int(math.Floor(now.Sub(weatherAnchor).Hours()))
}
func (w *weatherRules) waterState(place string, day int) byte {
	cfg, ok := w.Cycles[place]
	if !ok {
		return 0
	}
	type split struct{ normal, rising int }
	var choices []split
	for a := cfg.Normal[0]; a <= cfg.Normal[1]; a++ {
		for b := cfg.Rising[0]; b <= cfg.Rising[1]; b++ {
			v := 13 - a - b
			if v >= cfg.Falling[0] && v <= cfg.Falling[1] {
				choices = append(choices, split{a, b})
			}
		}
	}
	delta := day - weatherAnchorDay
	pos := (delta%13 + 13) % 13
	n := split{6, 3}
	if len(choices) > 0 {
		n = choices[newWeatherRandom(w.Seed, place, "cycle", (delta-pos)/13).choose(len(choices))]
	}
	if pos < n.normal {
		return w.Water.Normal
	}
	if pos < n.normal+n.rising {
		return w.Water.Rising
	}
	return w.Water.Falling
}
func (w *weatherRules) day(place string, d int) dailyWeather {
	r := newWeatherRandom(w.Seed, place, "day", d)
	var total float64
	for _, v := range w.Daily.Weights {
		total += v
	}
	pick := r.unit() * total
	name := w.Daily.Types[len(w.Daily.Types)-1]
	for i, v := range w.Daily.Weights {
		if pick < v {
			name = w.Daily.Types[i]
			break
		}
		pick -= v
	}
	wind, ok := w.Wind[place]
	if !ok {
		wind = w.Wind["_default"]
	}
	r.uniform(w.Daily.Wind[0], w.Daily.Wind[1])
	band, limit := wind.Typical, wind.Range
	if name == "thunderstorm" {
		band = bounds{max(limit[0], w.Daily.Thunder.Min*3.6), min(limit[1], w.Daily.Thunder.Max*3.6)}
		limit = band
	} else {
		if r.unit() < wind.Chance {
			band = wind.Storm
		}
		if wind.Strict {
			limit = band
		}
	}
	speed := r.uniform(band[0], band[1])
	offset := r.uniform(-w.Daily.Air, w.Daily.Air)
	return dailyWeather{w.Daily.Profiles[name], w.waterState(place, d), byte(r.choose(9)), offset, speed, wind.Jitter, limit}
}
func f32(b []byte, v float64) []byte { return le.AppendUint32(b, math.Float32bits(float32(v))) }
func object(id uint32) []byte        { return le.AppendUint32([]byte{1}, id) }
func objectList(id uint32, tag string, n uint16) []byte {
	b := append(object(id), 3, byte(len(tag)))
	b = append(b, tag...)
	return le.AppendUint16(b, n)
}
func (m mapSpec) encode(name string, w *weatherRules, day int) []byte {
	if !m.Weather {
		return m.Original
	}
	plan, forecast := objectList(202, "98", 48), objectList(203, "101", 8)
	var mean float64
	for _, v := range m.Climate {
		mean += v[0] / 24
	}
	for i := 0; i < 8; i++ {
		d := day + i
		v := w.day(name, d)
		forecast = append(forecast, object(204)...)
		forecast = le.AppendUint32(forecast, uint32(d))
		forecast = append(forecast, v.profile.Icon)
		forecast = f32(forecast, mean+v.tempOffset)
		forecast = f32(forecast, v.wind)
		forecast = append(forecast, v.water)
		if i >= 2 {
			continue
		}
		for h := 0; h < 24; h++ {
			r := newWeatherRandom(w.Seed, name, "hour", d, h)
			air := m.Climate[h][0] + v.tempOffset + r.uniform(-w.Hourly.Air, w.Hourly.Air)
			a := r.unit() * 2 * math.Pi
			rad := math.Sqrt(-2 * math.Log(1-r.unit()))
			speed := max(v.limit[0], min(v.limit[1], v.wind+v.jitter*math.Cos(a)*rad))
			plan = append(plan, object(201)...)
			plan = le.AppendUint32(plan, uint32(d))
			plan = le.AppendUint32(plan, uint32(h))
			plan = f32(plan, air)
			plan = f32(plan, v.profile.Cloud.sample(r))
			plan = f32(plan, v.profile.Rain.sample(r))
			plan = f32(plan, v.profile.Thunder.sample(r))
			plan = f32(plan, speed)
			plan = append(plan, v.dir)
			plan = f32(plan, v.profile.Fog.sample(r))
			plan = append(plan, v.water)
		}
	}
	out := append([]byte{}, m.Prefix...)
	out = append(out, plan...)
	out = append(out, m.Middle...)
	out = append(out, forecast...)
	return append(out, m.Suffix...)
}

// temperature reads the current hour's air temperature from the encoded map:
// DTO201 rows start after the DTO202 object and array headers, 39 bytes each,
// with air the first float after the day and hour.
func (m mapSpec) temperature(encoded []byte, now time.Time) float64 {
	if !m.Weather {
		return 15
	}
	hour := int(math.Floor(now.Sub(weatherAnchor).Seconds() / 150))
	hour = (hour%24 + 24) % 24
	off := len(m.Prefix) + 11 + hour*39 + 13
	return float64(math.Float32frombits(le.Uint32(encoded[off:])))
}

// temperature for a map by name; unknown maps use the default 15 degrees.
// It is weather.air_temperature at full precision: the same hourly value the
// encoded plan carries as a float32.
func (a *sceneAssets) temperature(name string, now time.Time) float64 {
	m, ok := a.Maps[name]
	if !ok || !m.Weather {
		return 15
	}
	hour := int(math.Floor(now.Sub(weatherAnchor).Seconds() / 150))
	hour = (hour%24 + 24) % 24
	d := worldDay(now)
	v := a.Rules.day(name, d)
	r := newWeatherRandom(a.Rules.Seed, name, "hour", d, hour)
	return m.Climate[hour][0] + v.tempOffset + r.uniform(-a.Rules.Hourly.Air, a.Rules.Hourly.Air)
}
