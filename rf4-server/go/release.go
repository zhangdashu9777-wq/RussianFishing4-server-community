package main

import (
	"bytes"
	"database/sql"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"
)

type residentConfig struct {
	Enabled bool
	Min     int `json:"name_min_length"`
	Max     int `json:"name_max_length"`
	Limit   int `json:"history_limit"`
}

func (m *fishMarket) residentRules() (residentConfig, error) {
	r := residentConfig{true, 2, 24, 50}
	b, err := os.ReadFile(filepath.Join(m.dir, "namedfish_rules.json"))
	if err != nil {
		return r, err
	}
	err = json.Unmarshal(b, &r)
	if r.Limit < 1 {
		r.Limit = 50
	}
	return r, err
}
func releaseArgs(b []byte, r residentConfig) ([]byte, string, error) {
	invalid := errors.New("放生请求参数无效。")
	if len(b) < 36 || (b[0] != 2 && b[0] != 3) || b[1] != 0 || b[2] != 12 || b[19] != 12 || bytes.Equal(b[3:19], uuid.Nil[:]) || bytes.Equal(b[20:36], uuid.Nil[:]) {
		return nil, "", invalid
	}
	rest := b[36:]
	name := ""
	if b[0] == 3 {
		switch {
		case len(rest) >= 1 && rest[0] == 0:
			rest = rest[1:]
		case len(rest) >= 2 && rest[0] == 20:
			n := int(rest[1])
			if len(rest) < n+2 || !utf8.Valid(rest[2:2+n]) {
				return nil, "", invalid
			}
			name = strings.TrimSpace(string(rest[2 : 2+n]))
			rest = rest[2+n:]
		default:
			return nil, "", invalid
		}
	}
	if len(rest) != 0 && !(len(rest) == 1 && rest[0] == 0) {
		return nil, "", invalid
	}
	if name != "" && (utf8.RuneCountInString(name) < r.Min || utf8.RuneCountInString(name) > r.Max || strings.IndexFunc(name, func(c rune) bool { return c < 32 }) >= 0) {
		return nil, "", errors.New("放生名称长度或字符无效。")
	}
	return b[20:36], name, nil
}
func (s *service) releaseFish(user int64, args []byte) ([]byte, error) {
	rules, err := s.catalog.market.residentRules()
	if err != nil {
		return nil, err
	}
	guid, name, err := releaseArgs(args, rules)
	if err != nil {
		return nil, err
	}
	reply := append(object(807), 0, 0, 0, 0, 0, 0)
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	var f keepnetFish
	err = f.scan(tx.QueryRow("SELECT "+fishColumns+` FROM catch_pending p WHERE userid=? AND guid=? AND NOT EXISTS
        (SELECT 1 FROM catch_dispositions d WHERE d.userid=p.userid AND d.guid=p.guid)`, user, guid))
	if err == sql.ErrNoRows {
		return reply, nil
	}
	if err != nil {
		return nil, err
	}
	if f.resident != "" || name != "" {
		if err = releaseResident(tx, user, f, name, rules); err != nil {
			return nil, err
		}
	}
	if _, err = tx.Exec("INSERT INTO catch_dispositions(userid,guid,action,namedfish_id) VALUES(?,?,'release',nullif(?,''))", user, guid, f.resident); err != nil {
		return nil, err
	}
	if _, err = tx.Exec("DELETE FROM catch_pending WHERE userid=? AND guid=?", user, guid); err != nil {
		return nil, err
	}
	return reply, tx.Commit()
}
func releaseResident(tx *sql.Tx, user int64, f keepnetFish, name string, rules residentConfig) error {
	row := catchRow{id: f.species, place: f.place, bait: f.bait, grams: int64(f.weight), length: f.length, caught: f.caught}
	if f.resident == "" {
		if !rules.Enabled {
			return errors.New("明星居民命名暂未启用。")
		}
		if f.size != 4 {
			return errors.New("只有蓝冠鱼可以命名。")
		}
		if f.place == "" || f.species == "" {
			return errors.New("鱼获缺少水域或鱼种。")
		}
		raw := []byte("[]")
		if f.bait != "" || f.caught != 0 {
			var err error
			raw, err = residentHistory("[]", 0, user, row, rules.Limit)
			if err != nil {
				return err
			}
		}
		created := int64(f.caught)
		if created == 0 {
			created = time.Now().Unix()
		}
		_, err := tx.Exec(`INSERT INTO named_fish(id,place,system_id,name,owner_userid,owner_name,bait_id,created_at,base_weight_g,base_length_m,caught_count,active,history)
        SELECT ?,?,?,?,userid,name,?,?,?,?,0,1,? FROM accounts WHERE userid=?`, uuid.NewString(), f.place, f.species, name, f.bait, created, f.weight, f.length, string(raw), user)
		return err
	}
	var place, species, history string
	var count int64
	var active bool
	err := tx.QueryRow("SELECT place,system_id,history,caught_count,active FROM named_fish WHERE id=?", f.resident).Scan(&place, &species, &history, &count, &active)
	if err == sql.ErrNoRows {
		return nil
	}
	if err != nil {
		return err
	}
	if place != f.place || species != f.species {
		return errors.New("明星居民身份与本次鱼获不一致。")
	}
	if !active {
		return nil
	}
	raw, err := residentHistory(history, count, user, row, rules.Limit)
	if err != nil {
		return err
	}
	_, err = tx.Exec("UPDATE named_fish SET name=coalesce(nullif(?,''),name),history=?,caught_count=caught_count+1 WHERE id=? AND active=1", name, string(raw), f.resident)
	return err
}
