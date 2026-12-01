package main

import (
	"bytes"
	"crypto/sha256"
	"database/sql"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"os"
	"strconv"
	"strings"
)

//go:embed skill_layout.json
var skillLayout []byte

type subSkill struct {
	ID, Offset, Cap int
	Threshold       float64
}
type skillGroup struct {
	ID, Progress int
	Skills       []subSkill
}
type skillCatalog struct {
	Digest     string
	Categories []skillGroup
	template   []byte
	extra      int
	resetGold  int
}

func (c *skillCatalog) initialize() error {
	if err := json.Unmarshal(skillLayout, c); err != nil {
		return err
	}
	digest := sha256.Sum256(c.template)
	if hex.EncodeToString(digest[:]) != c.Digest {
		return errors.New("unexpected skill template")
	}
	c.resetGold = 5
	for key, dst := range map[string]*int{"RF4_SKILL_RESET_GOLD": &c.resetGold, "RF4_SPARE_SKILL_POINTS": &c.extra} {
		if v, ok := os.LookupEnv(key); ok {
			n, err := strconv.Atoi(v)
			if err != nil || n < 0 || n > math.MaxInt32/100 {
				return errors.New("invalid " + key)
			}
			*dst = n
		}
	}
	return nil
}

type skillSnapshot struct {
	free     int
	progress [12]float64
	points   map[[2]int]int
}

func readSkillSnapshot(tx *sql.Tx, user int64, extra int) (skillSnapshot, error) {
	st := skillSnapshot{points: make(map[[2]int]int)}
	var level, rewards, spent int
	err := tx.QueryRow(`SELECT level,
        COALESCE((SELECT SUM(points) FROM skill_point_rewards WHERE userid=a.userid),0),
        COALESCE((SELECT SUM(points) FROM skill_points WHERE userid=a.userid),0)
        FROM accounts a WHERE userid=?`, user).Scan(&level, &rewards, &spent)
	if err != nil {
		return st, err
	}
	st.free = max(0, extra+rewards-max(0, spent)+min(max(level-1, 0), 18)+2*min(max(level-19, 0), 10)+3*min(max(level-29, 0), 10)+4*max(level-39, 0))
	rows, err := tx.Query("SELECT category,progress FROM skill_state WHERE userid=? AND category BETWEEN 1 AND 11", user)
	if err != nil {
		return st, err
	}
	defer rows.Close()
	for rows.Next() {
		var group int
		var p float64
		if err := rows.Scan(&group, &p); err != nil {
			return st, err
		}
		st.progress[group] = p
	}
	if err := rows.Err(); err != nil {
		return st, err
	}
	allocations, err := tx.Query("SELECT category,skill,points FROM skill_points WHERE userid=?", user)
	if err != nil {
		return st, err
	}
	defer allocations.Close()
	for allocations.Next() {
		var group, id, n int
		if err := allocations.Scan(&group, &id, &n); err != nil {
			return st, err
		}
		st.points[[2]int{group, id}] = n
	}
	return st, allocations.Err()
}
func (c *skillCatalog) encode(st skillSnapshot) []byte {
	out := bytes.Clone(c.template)
	le.PutUint32(out[5:], uint32(st.free))
	le.PutUint64(out[len(out)-9:], uint64(c.resetGold*100))
	for _, group := range c.Categories {
		p := st.progress[group.ID]
		le.PutUint32(out[group.Progress:], math.Float32bits(float32(p)))
		for _, skill := range group.Skills {
			n := st.points[[2]int{group.ID, skill.ID}]
			if skill.Cap >= 0 {
				n = min(n, skill.Cap)
			}
			i := skill.Offset
			le.PutUint32(out[i:], uint32(n))
			clear(out[i+4 : i+13])
			if p >= skill.Threshold {
				out[i+12] = 1
			}
		}
	}
	return out
}

// Integer arguments consist of a count, a flag byte, typed values and a tail.
func skillArguments(data []byte, count int) ([]int, bool) {
	if len(data) < 2 || int(data[0]) != count {
		return nil, false
	}
	data = data[2:]
	result := make([]int, 0, count)
	for range count {
		if len(data) < 1 {
			return nil, false
		}
		switch data[0] {
		case 0x0d, 0x10, 0x13:
			if len(data) < 5 {
				return nil, false
			}
			result = append(result, int(int32(le.Uint32(data[1:]))))
			data = data[5:]
		case 0x11:
			if len(data) < 9 {
				return nil, false
			}
			result = append(result, int(int64(le.Uint64(data[1:]))))
			data = data[9:]
		default:
			return nil, false
		}
	}
	return result, len(data) == 0 || (len(data) == 1 && data[0] <= 1)
}
func (s *service) skillTree(user int64, sub byte, args []byte) ([]byte, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	c := &s.catalog.skills
	st, err := readSkillSnapshot(tx, user, c.extra)
	if err != nil {
		return nil, err
	}
	switch sub {
	case 2:
		vals, ok := skillArguments(args, 2)
		if ok && st.free > 0 {
			for _, g := range c.Categories {
				if g.ID != vals[0] {
					continue
				}
				for _, sk := range g.Skills {
					k := [2]int{g.ID, sk.ID}
					n := st.points[k]
					if sk.ID != vals[1] || st.progress[g.ID] < sk.Threshold || sk.Cap >= 0 && n >= sk.Cap {
						continue
					}
					_, err = tx.Exec(`INSERT INTO skill_points(userid,category,skill,points) VALUES(?,?,?,?)
                        ON CONFLICT(userid,category,skill) DO UPDATE SET points=excluded.points`, user, g.ID, sk.ID, max(0, n)+1)
					if err != nil {
						return nil, err
					}
				}
			}
		}
	case 4:
		if _, ok := skillArguments(args, 0); ok || len(args) == 0 {
			if _, err = tx.Exec("DELETE FROM skill_points WHERE userid=?", user); err != nil {
				return nil, err
			}
		}
	}
	if sub != 1 {
		st, err = readSkillSnapshot(tx, user, c.extra)
		if err != nil {
			return nil, err
		}
	}
	if err = tx.Commit(); err != nil {
		return nil, err
	}
	return c.encode(st), nil
}

func (s *service) lastPlay(user int64, args []byte) ([]byte, error) {
	place := ""
	if len(args) >= 4 && args[2] == 0x14 && int(args[3])+4 <= len(args) {
		place = strings.ToValidUTF8(string(args[4:4+int(args[3])]), "\uFFFD")
	}
	if place == "" {
		err := s.accounts.db.QueryRow("SELECT place FROM last_place WHERE userid=?", user).Scan(&place)
		if err != nil && err != sql.ErrNoRows {
			return nil, err
		}
		if place == "" || place == "level_tutorial" {
			place = "level_001_lake"
		}
	}
	name := []byte(place)
	if len(name) > 254 {
		name = name[:254]
	}
	out := le.AppendUint32([]byte{1}, 12802)
	out = append(out, 255)
	out = append(out, make([]byte, 25)...)
	out = append(out, 255, 255, 255, byte(len(name)))
	out = append(out, name...)
	return append(out, 0, 255), nil
}

func (s *service) resetSkillGroup(user int64, args []byte) ([]byte, []serverPush, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	vals, ok := skillArguments(args, 1)
	var pushes []serverPush
	c := &s.catalog.skills
	if ok && vals[0] >= 1 && vals[0] <= 11 {
		var money, gold int64
		cost := int64(c.resetGold) * 100
		err := tx.QueryRow("UPDATE accounts SET gold=gold-? WHERE userid=? AND gold>=? RETURNING money,gold", cost, user, cost).Scan(&money, &gold)
		if err != nil && err != sql.ErrNoRows {
			return nil, nil, err
		}
		if err == nil {
			if _, err = tx.Exec("DELETE FROM skill_points WHERE userid=? AND category=?", user, vals[0]); err != nil {
				return nil, nil, err
			}
			pushes = []serverPush{walletPush(money, gold)}
		}
	}
	st, err := readSkillSnapshot(tx, user, c.extra)
	if err != nil {
		return nil, nil, err
	}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	return c.encode(st), pushes, nil
}
