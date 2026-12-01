package main

import (
	"bytes"
	"database/sql"
	_ "embed"
	"encoding/json"
	"errors"
	"slices"
	"time"
	"unicode/utf8"
)

//go:embed scene_data.json
var sceneData []byte

const homeLake = "level_001_lake"

type mapSpec struct {
	Prefix, Middle, Suffix, Original []byte
	Climate                          [24][2]float64
	Fee                              *int64
	Weather                          bool
}
type sceneAssets struct {
	Maps     map[string]mapSpec
	Profiles map[int]struct {
		Raw                  []byte
		Vitals               int
		Houses, Owned, Tours [2]int
	}
	Joins map[int][]byte
	Slots map[int][]byte
	Rules weatherRules
}
type sceneSession struct {
	restore  bool
	lastList time.Time
	listed   int
}
type scenePlayer struct {
	id                     int64
	name                   string
	level                  int
	xp, money, gold        int64
	last, returnPlace      string
	confined, premiumUntil int64
}

func loadScenePlayer(tx *sql.Tx, id int64) (scenePlayer, error) {
	p := scenePlayer{id: id}
	err := tx.QueryRow(`SELECT a.name,a.level,a.exp,a.money,a.gold,COALESCE(l.place,''),COALESCE(r.return_place,''),COALESCE(r.confined_until,0),COALESCE(e.premium_until,0)
        FROM accounts a LEFT JOIN xp_entitlements e ON e.userid=a.userid LEFT JOIN last_place l ON l.userid=a.userid LEFT JOIN admin_restrictions r ON r.userid=a.userid WHERE a.userid=?`, id).Scan(&p.name, &p.level, &p.xp, &p.money, &p.gold, &p.last, &p.returnPlace, &p.confined, &p.premiumUntil)
	return p, err
}
func (p scenePlayer) destination(name string, now time.Time) string {
	if p.confined == -1 || p.confined > now.Unix() {
		return "level_ban"
	}
	if name == "level_ban" {
		name = p.returnPlace
	}
	if name == "" || name == "level_tutorial" {
		return homeLake
	}
	return name
}
func (s *service) profile(tx *sql.Tx, p scenePlayer, variant int, now time.Time, temp float64) ([]byte, error) {
	form := s.catalog.scene.Profiles[variant]
	if len(p.name) > 254 || !utf8.ValidString(p.name) || p.level < 1 {
		return nil, errors.New("角色档案无效。")
	}
	st, err := readSkillSnapshot(tx, p.id, s.catalog.skills.extra)
	if err != nil {
		return nil, err
	}
	b := bytes.Clone(form.Raw)
	// DTO307 before its placeholder nickname is expanded: membership kind
	// followed by the FILETIME expiry, shared by login and map-entry profiles.
	b[61] = 0
	clear(b[62:70])
	if p.premiumUntil > now.Unix() && p.premiumUntil < 253402300800 {
		b[61] = 1
		le.PutUint64(b[62:70], uint64(p.premiumUntil+11644473600)*10000000)
	}
	le.PutUint32(b[5:], uint32(p.id))
	le.PutUint32(b[11:], uint32(p.level))
	var into, next int64
	if p.level <= len(levelXP) {
		start := levelXP[p.level-1]
		into = max(int64(0), p.xp-start)
		if p.level < len(levelXP) {
			next = levelXP[p.level] - start
		}
	}
	for i, n := range []int64{p.xp, into, next} {
		le.PutUint64(b[15+8*i:], uint64(n))
	}
	le.PutUint32(b[39:], uint32(st.free))
	le.PutUint64(b[43:], uint64(p.money))
	le.PutUint64(b[51:], uint64(p.gold))
	// The saved condition (DTO308), after adopting this map's air temperature.
	condition, err := s.refreshVitals(tx, p.id, temp, now)
	if err != nil {
		return nil, err
	}
	copy(b[form.Vitals:], vitalsElement(condition, now))
	// Houses, permanent access and fishing tours belong to this account.
	if b, err = s.profileOwnership(tx, p.id, b, form.Houses, form.Owned, form.Tours); err != nil {
		return nil, err
	}
	b, err = profileStats(tx, p.id, p.level, p.premiumUntil, b, now)
	if err != nil {
		return nil, err
	}
	result := append([]byte{}, b[:9]...)
	result = append(result, byte(len(p.name)))
	result = append(result, p.name...)
	return append(result, b[11:]...), nil
}
func (s *service) equippedSlots(tx *sql.Tx, user int64) (map[int]string, error) {
	slots := map[int]string{}
	for k, v := range s.catalog.scene.Slots {
		slots[k] = string(v)
	}
	rows, err := tx.Query("SELECT slot,guid FROM equipment_slots WHERE userid=? ORDER BY slot", user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	explicitRod := false
	for rows.Next() {
		var slot int
		var guid []byte
		if err = rows.Scan(&slot, &guid); err != nil {
			return nil, err
		}
		if slot < 0 || slot > 65535 {
			continue
		}
		if slot == 4 {
			explicitRod = true
		}
		if len(guid) == 16 {
			slots[slot] = string(guid)
		} else {
			delete(slots, slot)
		}
	}
	if err = rows.Err(); err != nil {
		return nil, err
	}
	if !explicitRod {
		rod, err := (castReader{tx, user, &s.catalog.cast, s.accounts.classes}).fallbackRod()
		if err != nil {
			return nil, err
		}
		if len(rod) == 16 {
			slots[4] = string(rod)
		}
	}
	return slots, nil
}
func (s *service) sceneSlots(tx *sql.Tx, user int64) ([]byte, error) {
	slots, err := s.equippedSlots(tx, user)
	if err != nil {
		return nil, err
	}
	ids := make([]int, 0, len(slots))
	for id := range slots {
		ids = append(ids, id)
	}
	slices.Sort(ids)
	out := le.AppendUint16([]byte{3, 2, '6', '5'}, uint16(len(ids)))
	for _, id := range ids {
		out = append(out, object(136)...)
		out = le.AppendUint16(out, uint16(id))
		out = append(out, slots[id]...)
	}
	return out, nil
}
func sceneName(args []byte) string {
	if len(args) < 4 || args[2] != 20 || int(args[3]) > len(args)-4 {
		return ""
	}
	return string(args[4 : 4+int(args[3])])
}
func sceneCommand(main, sub byte) bool {
	return main == 3 && sub == 1 || main == 1 && (sub == 12 || sub == 13 || sub == 14 || sub == 17) || main == 11 && sub == 1
}
func (s *service) sceneCall(session *sceneSession, id int64, main, sub byte, args []byte, now time.Time) ([]byte, []serverPush, error) {
	assets := &s.catalog.scene
	requested := sceneName(args)
	if main == 1 && sub == 12 {
		m, ok := assets.Maps[requested]
		if !ok {
			return nil, nil, errors.New("地图名称无效。")
		}
		if now.Sub(session.lastList) > 10*time.Second {
			session.listed = 0
		}
		session.listed++
		session.lastList = now
		return m.encode(requested, &assets.Rules, worldDay(now)), nil, nil
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	p, err := loadScenePlayer(tx, id)
	if err != nil {
		return nil, nil, err
	}
	if main == 11 {
		b, err := s.sceneSlots(tx, id)
		return b, nil, err
	}
	name := p.destination(p.last, now)
	if _, ok := assets.Maps[name]; !ok {
		name = homeLake
	}
	entering := main == 1 && (sub == 14 || sub == 17)
	if entering {
		picked := session.listed >= 3 && now.Sub(session.lastList) < 120*time.Second
		if sub != 17 || p.last == "" {
			if requested == "" {
				return nil, nil, errors.New("地图名称无效。")
			}
			if !(session.restore && !picked && requested == homeLake && p.last != "") {
				name = p.destination(requested, now)
			}
		}
	}
	m, ok := assets.Maps[name]
	if !ok || m.Fee == nil {
		return nil, nil, errors.New("此地图尚无有效的进入配置。")
	}
	day := worldDay(now)
	mapBytes := m.encode(name, &assets.Rules, day)
	temp := m.temperature(mapBytes, now)
	if main == 3 {
		b, err := s.profile(tx, p, 3, now, temp)
		return b, nil, err
	}
	var pushes []serverPush
	tourAccess := false
	var tour tourDelta
	if entering {
		if tourAccess, tour, err = s.enterPlace(tx, id, p.last, name, float64(now.UnixNano())/1e9); err != nil {
			return nil, nil, err
		}
	}
	if entering && p.last != name && *m.Fee > 0 && !tourAccess {
		var owned bool
		if err = tx.QueryRow("SELECT EXISTS(SELECT 1 FROM travel_ownership WHERE userid=? AND place=? AND kind IN ('permanent','house'))", id, name).Scan(&owned); err != nil {
			return nil, nil, err
		}
		if !owned {
			if p.money < *m.Fee {
				return nil, nil, errors.New("银币余额不足，无法进入此地图。")
			}
			p.money -= *m.Fee
			if _, err = tx.Exec("UPDATE accounts SET money=? WHERE userid=?", p.money, id); err != nil {
				return nil, nil, err
			}
			pushes = []serverPush{walletPush(p.money, p.gold)}
		}
	}
	if name != p.last {
		if _, err = tx.Exec(`INSERT INTO last_place(userid,place,at) VALUES(?,?,?) ON CONFLICT(userid) DO UPDATE SET place=excluded.place,at=excluded.at`, id, name, now.Unix()); err != nil {
			return nil, nil, err
		}
	}
	var b []byte
	if entering {
		profile, err := s.profile(tx, p, int(sub), now, temp)
		if err != nil {
			return nil, nil, err
		}
		slots, err := s.sceneSlots(tx, id)
		if err != nil {
			return nil, nil, err
		}
		b = append(object(98765), mapBytes...)
		b = append(b, assets.Joins[int(sub)]...)
		b = append(b, profile...)
		b = append(b, slots...)
		more, err := s.tourPushes(tx, id, tour)
		if err != nil {
			return nil, nil, err
		}
		pushes = append(pushes, more...)
	} else {
		b = append(object(206), mapBytes...)
		b = append(b, 0)
	}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	if entering {
		*session = sceneSession{}
	}
	return b, pushes, nil
}
func (a *sceneAssets) load() error { return json.Unmarshal(sceneData, a) }
