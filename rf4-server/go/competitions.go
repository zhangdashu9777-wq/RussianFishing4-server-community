package main

import (
	"bytes"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

// Competition lobbies (rf4server.competitions, rf4state.competitions):
// 6/4 creates one lobby per owner, 6/2 shows it, 6/3 its standings, 6/1
// lists open lobbies and 6/8 cancels. Fees, passwords and scoring are not
// settled locally; other group-6 actions fail with a business error.

const competitionSchema = `CREATE TABLE IF NOT EXISTS competition_lobbies(id TEXT PRIMARY KEY,owner INTEGER NOT NULL,parameters TEXT NOT NULL,
    fingerprint TEXT NOT NULL,created_at INTEGER NOT NULL,cancelled_at INTEGER);
    CREATE UNIQUE INDEX IF NOT EXISTS competition_owner_active ON competition_lobbies(owner) WHERE cancelled_at IS NULL;
    CREATE TABLE IF NOT EXISTS competition_create_requests(userid INTEGER NOT NULL,request_id TEXT NOT NULL,fingerprint TEXT NOT NULL,
    competition_id TEXT NOT NULL,PRIMARY KEY(userid,request_id));
    CREATE TABLE IF NOT EXISTS competition_cancel_requests(userid INTEGER NOT NULL,request_id TEXT NOT NULL,competition_id TEXT,
    PRIMARY KEY(userid,request_id));`

var errCompetitionArgs = errors.New("比赛请求参数无效。")

// competitionError is a business refusal shown as it is.
type competitionError struct{ msg string }

func (e competitionError) Error() string { return e.msg }

// dto1Fields is DTO1's wire order: name, kind ("s8", "s32", "b", "u8",
// "i32", "i64", "f32", "sa" string array, "oa" object array).
var dto1Fields = [][2]string{
	{"cahhdnicmbn", "s8"}, {"nmimkghpoig", "i32"}, {"kdihicjpggi", "s32"}, {"fopghcfbnnb", "u8"}, {"opllepjpnnk", "i64"},
	{"nlgdmdafmpj", "u8"}, {"ecdgbohiooi", "u8"}, {"celfaalpngg", "i32"}, {"dhaenhabecc", "s8"}, {"dplgljpgnhb", "b"},
	{"focbbngicfc", "i64"}, {"pijhcepcpdi", "b"}, {"jjjldlbcman", "b"}, {"hboieaoebjn", "i32"}, {"acmpcmegfjj", "i32"},
	{"abodhniepao", "b"}, {"fganmgjlifl", "u8"}, {"fgnehjfonbl", "b"}, {"dhmdgifbcme", "u8"}, {"aokjbjggjmg", "b"},
	{"kmhbdgfcbfd", "u8"}, {"pkicepplhca", "u8"}, {"poenepaeehe", "sa"}, {"ciakccpnncd", "oa"}, {"koadaccifnb", "i64"},
	{"ilndigcmhik", "f32"}, {"cddnjehkknm", "s8"}, {"mldegklibie", "i32"}, {"afehdmaedoi", "i32"}, {"fgggjakodbb", "b"},
	{"nkebgeoajep", "u8"},
}

type wireReader struct {
	b   []byte
	pos int
	bad bool
}

func (r *wireReader) take(n int) []byte {
	if r.bad || n < 0 || r.pos+n > len(r.b) {
		r.bad = true
		return make([]byte, max(n, 0))
	}
	r.pos += n
	return r.b[r.pos-n : r.pos]
}

func (r *wireReader) text(n int) (string, bool) {
	raw := r.take(n)
	if !utf8.Valid(raw) {
		r.bad = true
	}
	return string(raw), true
}

// readDTO1 decodes a canonical DTO1; nil values are nulls.
func readDTO1(r *wireReader) map[string]any {
	if !bytes.Equal(r.take(5), object(1)) {
		r.bad = true
		return nil
	}
	out := map[string]any{}
	for _, f := range dto1Fields {
		switch f[1] {
		case "s8":
			n := int(r.take(1)[0])
			if n == 0xff {
				out[f[0]] = nil
			} else {
				out[f[0]], _ = r.text(n)
			}
		case "s32":
			n := le.Uint32(r.take(4))
			if n == 0x7fffffff {
				out[f[0]] = nil
			} else if n > 1<<20 {
				r.bad = true
			} else {
				out[f[0]], _ = r.text(int(n))
			}
		case "b":
			v := r.take(1)[0]
			if v > 1 {
				r.bad = true
			}
			out[f[0]] = v == 1
		case "u8":
			out[f[0]] = int64(r.take(1)[0])
		case "i32":
			out[f[0]] = int64(int32(le.Uint32(r.take(4))))
		case "i64":
			out[f[0]] = int64(le.Uint64(r.take(8)))
		case "f32":
			out[f[0]] = float64(math.Float32frombits(le.Uint32(r.take(4))))
		case "sa":
			switch r.take(1)[0] {
			case 0:
				out[f[0]] = nil
			case 4:
				var list []string
				for range le.Uint16(r.take(2)) {
					s, _ := r.text(int(le.Uint32(r.take(4))))
					list = append(list, s)
				}
				out[f[0]] = list
			default:
				r.bad = true
			}
		case "oa":
			switch r.take(1)[0] {
			case 0:
			case 3:
				r.take(int(r.take(1)[0]))
				for range le.Uint16(r.take(2)) {
					switch r.take(1)[0] {
					case 0:
					case 1:
						if le.Uint32(r.take(4)) != 3 {
							r.bad = true
						}
						r.take(6)
					default:
						r.bad = true
					}
				}
			default:
				r.bad = true
			}
		}
		if r.bad {
			return nil
		}
	}
	return out
}

func validText(s string, maximum int, empty bool) (string, bool) {
	if utf8.RuneCountInString(s) > maximum || !empty && strings.TrimSpace(s) == "" {
		return "", false
	}
	for _, c := range s {
		if !unicode.In(c, unicode.L, unicode.M, unicode.N, unicode.P, unicode.S, unicode.Z) {
			return "", false
		}
	}
	return strings.TrimSpace(s), true
}

type competitionMaps struct {
	places map[string]bool
	fish   map[string]bool
}

func (s *service) competitionMaps() competitionMaps {
	m := competitionMaps{map[string]bool{}, map[string]bool{}}
	var raw map[string]struct{ Fish []struct{ ID string } }
	if readJSON(filepath.Join(filepath.Dir(s.catalog.dir), "F_DATA"), "map_fish_manual.json", &raw) == nil {
		for place, info := range raw {
			m.places[place] = true
			for _, f := range info.Fish {
				id := f.ID
				if v, ok := wireSpecies[id]; ok {
					id = v
				}
				m.fish[id] = true
			}
		}
	}
	return m
}

var lobbyRegion = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)

// competitionParameters is create_parameters: only the editable fields,
// with every flag derived from its option.
func (s *service) competitionParameters(f map[string]any, password any) (map[string]any, error) {
	name, _ := f["kdihicjpggi"].(string)
	if _, isString := f["kdihicjpggi"].(string); !isString {
		return nil, errCompetitionArgs
	}
	name, ok := validText(name, 32, false)
	if !ok {
		return nil, errCompetitionArgs
	}
	fee := f["focbbngicfc"].(int64)
	if fee < 0 {
		return nil, errCompetitionArgs
	}
	if fee != 0 {
		return nil, competitionError{"本地比赛暂未接入奖金结算，请将报名费设为0。"}
	}
	if pw, _ := password.(string); f["dplgljpgnhb"] == true || pw != "" {
		return nil, competitionError{"本地比赛暂未接入密码报名，请关闭比赛密码。"}
	}
	maps := s.competitionMaps()
	place, _ := f["dhaenhabecc"].(string)
	if place, ok = validText(place, 128, true); !ok || place != "" && !maps.places[place] {
		return nil, errCompetitionArgs
	}
	region, _ := f["cddnjehkknm"].(string)
	if region == "" {
		region = "GL"
	}
	if region, ok = validText(region, 16, false); !ok || !lobbyRegion.MatchString(region) {
		return nil, errCompetitionArgs
	}
	sel := map[string]any{"kdihicjpggi": name, "dhaenhabecc": place, "cddnjehkknm": region, "focbbngicfc": int64(0),
		"pijhcepcpdi": false, "dplgljpgnhb": false, "jjjldlbcman": true}
	for _, r := range []struct {
		key       string
		low, high int64
	}{{"nlgdmdafmpj", 1, 5}, {"ecdgbohiooi", 1, 4}, {"celfaalpngg", 2, 100}, {"hboieaoebjn", 1, 1000}, {"acmpcmegfjj", 1, 1000},
		{"fganmgjlifl", 0, 5}, {"dhmdgifbcme", 0, 60}, {"kmhbdgfcbfd", 0, 16}, {"nkebgeoajep", 0, 10}, {"pkicepplhca", 1, 11}} {
		v, _ := f[r.key].(int64)
		if v < r.low || v > r.high {
			return nil, errCompetitionArgs
		}
		sel[r.key] = v
	}
	if rig := sel["dhmdgifbcme"].(int64); rig >= 36 && rig <= 49 {
		return nil, errCompetitionArgs
	}
	condition := sel["pkicepplhca"].(int64)
	if condition == 9 {
		return nil, competitionError{"此比赛胜利条件暂未支持。"}
	}
	if sel["hboieaoebjn"].(int64) > sel["acmpcmegfjj"].(int64) {
		return nil, errCompetitionArgs
	}
	for _, p := range [][2]string{{"abodhniepao", "fganmgjlifl"}, {"fgnehjfonbl", "dhmdgifbcme"}, {"aokjbjggjmg", "kmhbdgfcbfd"}, {"fgggjakodbb", "nkebgeoajep"}} {
		sel[p[0]] = sel[p[1]].(int64) != 0
	}
	fishes, _ := f["poenepaeehe"].([]string)
	if fishes != nil {
		if len(fishes) > 3 {
			return nil, errCompetitionArgs
		}
		seen := map[string]bool{}
		for k, fish := range fishes {
			fish, ok := validText(fish, 128, false)
			if !ok {
				return nil, errCompetitionArgs
			}
			if v, known := wireSpecies[fish]; known {
				fish = v
			}
			if !maps.fish[fish] || seen[fish] {
				return nil, errCompetitionArgs
			}
			seen[fish] = true
			fishes[k] = fish
		}
		if len(fishes) > 0 {
			sel["poenepaeehe"] = fishes
		}
	}
	required := 0
	switch condition {
	case 3:
		required = 3
	case 1, 4, 7, 10:
		required = 1
	}
	if len(fishes) != required {
		return nil, errCompetitionArgs
	}
	return map[string]any{"name": name, "fee": int64(0), "fields": sel}, nil
}

// compactJSON is json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",",":")).
func compactJSON(v any) string {
	switch x := v.(type) {
	case map[string]any:
		keys := make([]string, 0, len(x))
		for k := range x {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		parts := make([]string, len(keys))
		for i, k := range keys {
			parts[i] = pyJSON(k) + ":" + compactJSON(x[k])
		}
		return "{" + strings.Join(parts, ",") + "}"
	case []string:
		parts := make([]string, len(x))
		for i, s := range x {
			parts[i] = pyJSON(s)
		}
		return `{"strings":[` + strings.Join(parts, ",") + "]}"
	case int64:
		return strconv.FormatInt(x, 10)
	}
	return pyJSON(v)
}

type lobby struct {
	id, params string
	owner      int64
	cancelled  sql.NullInt64
}

// competitionDefinition is competitions.definition (DTO1).
func competitionDefinition(l *lobby) ([]byte, error) {
	if l == nil {
		return []byte{0}, nil
	}
	var p struct{ Fields map[string]json.RawMessage }
	d := json.NewDecoder(strings.NewReader(l.params))
	d.UseNumber()
	if err := d.Decode(&p); err != nil {
		return nil, err
	}
	str := func(k string) (string, bool) {
		var s *string
		if raw, ok := p.Fields[k]; !ok || json.Unmarshal(raw, &s) != nil || s == nil {
			return "", false
		}
		return *s, true
	}
	num := func(k string) int64 {
		var n json.Number
		_ = json.Unmarshal(p.Fields[k], &n)
		v, _ := n.Int64()
		return v
	}
	fixed := map[string]int64{"nmimkghpoig": l.owner, "fopghcfbnnb": 1, "focbbngicfc": 0, "opllepjpnnk": 0, "koadaccifnb": 0}
	b := object(1)
	for _, f := range dto1Fields {
		key := f[0]
		switch f[1] {
		case "s8", "s32":
			s, ok := str(key)
			if key == "cahhdnicmbn" {
				s, ok = l.id, true
			}
			switch {
			case !ok && f[1] == "s8":
				b = append(b, 0xff)
			case !ok:
				b = le.AppendUint32(b, 0x7fffffff)
			case f[1] == "s8":
				if len(s) > 254 {
					return nil, errors.New("比赛字段过长。")
				}
				b = putStr8(b, s)
			default:
				b = append(le.AppendUint32(b, uint32(len(s))), s...)
			}
		case "b":
			var v bool
			_ = json.Unmarshal(p.Fields[key], &v)
			if v {
				b = append(b, 1)
			} else {
				b = append(b, 0)
			}
		case "u8", "i32", "i64":
			v, ok := fixed[key]
			if !ok {
				v = num(key)
			}
			switch f[1] {
			case "u8":
				b = append(b, byte(v))
			case "i32":
				b = le.AppendUint32(b, uint32(v))
			default:
				b = le.AppendUint64(b, uint64(v))
			}
		case "f32":
			b = le.AppendUint32(b, 0)
		case "sa":
			var fishes struct{ Strings []string }
			if raw, ok := p.Fields[key]; !ok || json.Unmarshal(raw, &fishes) != nil {
				b = append(b, 0)
				continue
			}
			b = le.AppendUint16(append(b, 4), uint16(len(fishes.Strings)))
			for _, s := range fishes.Strings {
				b = append(le.AppendUint32(b, uint32(len(s))), s...)
			}
		case "oa":
			b = le.AppendUint16(append(b, 3, 1, '5'), 1)
			b = append(le.AppendUint32(append(b, object(3)...), uint32(l.owner)), 0, 1)
		}
	}
	return b, nil
}

// lobbyResults is competitions.lobby_results (DTO4): the owner alone, no score.
func lobbyResults(l *lobby) []byte {
	if l == nil {
		return []byte{0}
	}
	score := le.AppendUint32(append(object(5), 3, 1, '9', 0, 0), 0)
	member := le.AppendUint32(object(6), 0)
	member = le.AppendUint64(append(member, 0), 0)
	member = append(append(member, 0), score...)
	member = append(le.AppendUint32(member, uint32(l.owner)), 0, 1)
	b := le.AppendUint16(append(object(4), 3, 1, '8'), 1)
	b = append(append(b, member...), 0)
	return append(append(b, score...), score...)
}

func scanLobby(row interface{ Scan(...any) error }) (*lobby, error) {
	var l lobby
	err := row.Scan(&l.id, &l.owner, &l.params, &l.cancelled)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	return &l, err
}

// competitionArgs is competitions.parse_args: strict framing, DTO1/DTO2
// objects, strings and plain typed values.
func competitionArgs(b []byte) ([]any, []byte, error) {
	b = bytes.TrimPrefix(b, []byte{3, 3, '5', '2', '4'})
	if len(b) == 0 {
		return nil, nil, nil
	}
	if len(b) > 16384 || len(b) < 3 || b[1] != 0 || b[0] > 8 {
		return nil, nil, errCompetitionArgs
	}
	r := &wireReader{b: b, pos: 2}
	var values []any
	var marks []byte
	for range int(b[0]) {
		mark := r.take(1)[0]
		var v any
		switch mark {
		case 1:
			if r.pos+4 > len(b) {
				return nil, nil, errCompetitionArgs
			}
			switch le.Uint32(b[r.pos:]) {
			case 1:
				r.pos--
				v = readDTO1(r)
			case 2:
				r.pos--
				v = readFilter(r)
			default:
				return nil, nil, errCompetitionArgs
			}
		case 0x14:
			if n := int(r.take(1)[0]); n != 0xff {
				v, _ = r.text(n)
			}
		case 0x15:
			if n := int(le.Uint16(r.take(2))); n != 0xffff {
				v, _ = r.text(n)
			}
		case 0:
		case 0x0d:
			v = int64(int32(le.Uint32(r.take(4))))
		case 0x10:
			v = int64(le.Uint32(r.take(4)))
		case 0x0e, 0x0f:
			v = mark == 0x0e
		default:
			return nil, nil, errCompetitionArgs
		}
		if r.bad {
			return nil, nil, errCompetitionArgs
		}
		values = append(values, v)
		marks = append(marks, mark)
	}
	if tail := b[r.pos:]; !bytes.Equal(tail, []byte{0}) && !bytes.Equal(tail, []byte{1}) {
		return nil, nil, errCompetitionArgs
	}
	return values, marks, nil
}

type lobbyFilter struct {
	name, place, region                  string
	formats, conditions, durations, fees []int64
}

var filterEnums = map[string][]int64{"261": {0, 1, 2, 3, 4, 5}, "262": {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11}, "256": {1, 2, 3, 4}, "257": {0, 1, 2, 100}}

// readFilter is _filter_object: DTO2 with marker-7 enum arrays.
func readFilter(r *wireReader) *lobbyFilter {
	r.take(5)
	str := func() (string, bool) {
		n := le.Uint32(r.take(4))
		if n == 0x7fffffff {
			return "", false
		}
		if n > 512 {
			r.bad = true
			return "", false
		}
		s, _ := r.text(int(n))
		return s, true
	}
	enums := func(alias string) []int64 {
		if r.pos < len(r.b) && r.b[r.pos] == 0 {
			r.pos++
			return nil
		}
		if !bytes.Equal(r.take(2+len(alias)), append([]byte{7, byte(len(alias))}, alias...)) {
			r.bad = true
			return nil
		}
		n := int(le.Uint16(r.take(2)))
		if n > 32 {
			r.bad = true
			return nil
		}
		var out []int64
		for range n {
			v := int64(int32(le.Uint32(r.take(4))))
			if !slices.Contains(filterEnums[alias], v) {
				r.bad = true
			}
			out = append(out, v)
		}
		return out
	}
	f := &lobbyFilter{}
	f.name, _ = str()
	f.place, _ = str()
	r.take(8)
	f.formats, f.conditions, f.durations, f.fees = enums("261"), enums("262"), enums("256"), enums("257")
	f.region, _ = str()
	return f
}

// competitionCall answers group 6.
func (s *service) competitionCall(user int64, sub byte, args []byte, now time.Time) ([]byte, error) {
	values, marks, err := competitionArgs(args)
	if err != nil {
		return nil, err
	}
	expect := func(n int) error {
		if len(values) != n {
			return errCompetitionArgs
		}
		return nil
	}
	current := func(tx *sql.Tx) (*lobby, error) {
		return scanLobby(tx.QueryRow("SELECT id,owner,parameters,cancelled_at FROM competition_lobbies WHERE owner=? AND cancelled_at IS NULL", user))
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	switch sub {
	case 4:
		if expect(2) != nil || marks[0] != 1 || !slices.Contains([]byte{0, 0x14, 0x15}, marks[1]) {
			return nil, errCompetitionArgs
		}
		f, ok := values[0].(map[string]any)
		if !ok || f == nil {
			return nil, errCompetitionArgs
		}
		params, err := s.competitionParameters(f, values[1])
		if err != nil {
			return nil, err
		}
		packed := compactJSON(params)
		if len(packed) > 8192 {
			return nil, competitionError{"比赛参数过长。"}
		}
		sum := sha256.Sum256([]byte(packed))
		fingerprint := hex.EncodeToString(sum[:])
		var fp string
		active, err := scanLobby(tx.QueryRow("SELECT id,owner,parameters,cancelled_at FROM competition_lobbies WHERE owner=? AND cancelled_at IS NULL", user))
		if err != nil {
			return nil, err
		}
		if active != nil {
			_ = tx.QueryRow("SELECT fingerprint FROM competition_lobbies WHERE id=?", active.id).Scan(&fp)
			if fp != fingerprint {
				return nil, competitionError{"您已有未结束的比赛，请先取消当前比赛。"}
			}
		} else {
			active = &lobby{id: hex.EncodeToString(randomBytes(16)), owner: user, params: packed}
			if _, err = tx.Exec("INSERT INTO competition_lobbies VALUES(?,?,?,?,?,NULL)", active.id, user, packed, fingerprint, now.Unix()); err != nil {
				return nil, err
			}
		}
		out, err := competitionDefinition(active)
		if err != nil {
			return nil, err
		}
		return out, tx.Commit()
	case 2, 3:
		if expect(0) != nil {
			return nil, errCompetitionArgs
		}
		l, err := current(tx)
		if err != nil {
			return nil, err
		}
		if sub == 3 {
			return lobbyResults(l), nil
		}
		return competitionDefinition(l)
	case 1:
		if expect(1) != nil || marks[0] != 1 {
			return nil, errCompetitionArgs
		}
		f, ok := values[0].(*lobbyFilter)
		if !ok {
			return nil, errCompetitionArgs
		}
		for _, t := range []struct {
			s string
			n int
		}{{f.name, 128}, {f.place, 128}, {f.region, 16}} {
			if _, ok := validText(t.s, t.n, true); !ok {
				return nil, errCompetitionArgs
			}
		}
		rows, err := tx.Query("SELECT id,owner,parameters,cancelled_at FROM competition_lobbies WHERE cancelled_at IS NULL ORDER BY created_at DESC,id")
		if err != nil {
			return nil, err
		}
		defer rows.Close()
		var list [][]byte
		for rows.Next() && len(list) < 500 {
			l, err := scanLobby(rows)
			if err != nil {
				return nil, err
			}
			var p struct {
				Name   string
				Fields map[string]any
			}
			if json.Unmarshal([]byte(l.params), &p) != nil {
				continue
			}
			in := func(list []int64, key string) bool {
				v, _ := p.Fields[key].(float64)
				return slices.Contains(list, int64(v))
			}
			if !strings.Contains(strings.ToLower(p.Name), strings.ToLower(f.name)) ||
				f.place != "" && p.Fields["dhaenhabecc"] != f.place || f.region != "" && p.Fields["cddnjehkknm"] != f.region ||
				len(f.formats) > 0 && !slices.Contains(f.formats, 0) && !in(f.formats, "nlgdmdafmpj") ||
				len(f.conditions) > 0 && !in(f.conditions, "pkicepplhca") || len(f.durations) > 0 && !in(f.durations, "ecdgbohiooi") ||
				len(f.fees) > 0 && !slices.Contains(f.fees, 0) && !slices.Contains(f.fees, 100) {
				continue
			}
			el, err := competitionDefinition(l)
			if err != nil {
				return nil, err
			}
			list = append(list, el)
		}
		return namedArray("3", list), rows.Err()
	case 8:
		if expect(0) != nil {
			return nil, errCompetitionArgs
		}
		if _, err = tx.Exec("UPDATE competition_lobbies SET cancelled_at=? WHERE owner=? AND cancelled_at IS NULL", now.Unix(), user); err != nil {
			return nil, err
		}
		return []byte{0x0e}, tx.Commit()
	}
	return nil, competitionError{"本地比赛当前仅支持创建、查看和取消；此赛事操作尚未接入。"}
}
