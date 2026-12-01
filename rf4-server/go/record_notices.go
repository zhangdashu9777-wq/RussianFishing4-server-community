package main

import (
	"bytes"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"log"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

const recordNoticeSchema = `CREATE TABLE IF NOT EXISTS catch_record_notifications(userid INTEGER NOT NULL,
    guid BLOB NOT NULL CHECK(length(guid)=16),catch_rowid INTEGER NOT NULL,events_json TEXT NOT NULL,
    claimed_at REAL CHECK(claimed_at>=0),PRIMARY KEY(userid,guid));`

// Native chat templates for record notices (chat.RECORD_KINDS).
var recordNoticeKinds = map[string]byte{"absolute": 17, "pond": 19, "weekly": 21, "trophy": 26, "super": 25}

var noticePlaces struct {
	once   sync.Once
	places map[string]bool
}

// knownNoticePlaces are the waterbodies of the public 24/21 leaderboard.
func knownNoticePlaces(dir string) map[string]bool {
	noticePlaces.once.Do(func() {
		noticePlaces.places = map[string]bool{}
		var places map[string]json.RawMessage
		raw, err := os.ReadFile(filepath.Join(dir, "F_DATA", "map_fish_manual.json"))
		if err == nil && json.Unmarshal(raw, &places) == nil {
			for p := range places {
				noticePlaces.places[p] = true
			}
		} else {
			log.Printf("record notifications: waterbody catalog unavailable; pond notices disabled")
		}
	})
	return noticePlaces.places
}

type jsonField struct {
	key   string
	value any
}

// orderedJSON writes json.dumps(dict, separators=(",", ":"), ensure_ascii=False)
// of an insertion-ordered dict with scalar values.
func orderedJSON(b *bytes.Buffer, fields []jsonField) {
	b.WriteByte('{')
	for i, f := range fields {
		if i > 0 {
			b.WriteByte(',')
		}
		writePyJSON(b, f.key)
		b.WriteByte(':')
		writePyJSON(b, f.value)
	}
	b.WriteByte('}')
}

// prepareRecordNotices is recordnotifications.prepare: freeze this catch's
// record and trophy events in its award transaction.
func (s *service) prepareRecordNotices(tx *sql.Tx, user int64, guid []byte) error {
	var done int
	if err := tx.QueryRow("SELECT count(*) FROM catch_record_notifications WHERE userid=? AND guid=?", user, guid).Scan(&done); err != nil || done > 0 {
		return err
	}
	var rowid, weight, awardedAt int64
	var species, username string
	var place sql.NullString
	err := tx.QueryRow(`SELECT a.rowid,a.species,a.weight_g,a.place,a.awarded_at,u.name FROM catch_xp_awards a
        JOIN accounts u ON u.userid=a.userid WHERE a.userid=? AND a.guid=?`, user, guid).Scan(&rowid, &species, &weight, &place, &awardedAt, &username)
	if err != nil {
		return err
	}
	before, err := recordRanges(tx, user, species, place.String, float64(awardedAt), guid)
	if err != nil {
		return err
	}
	var cutoff int64
	if err = tx.QueryRow("SELECT after_rowid FROM record_epoch WHERE name='v1'").Scan(&cutoff); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return err
	}
	var placeValue any
	if place.Valid {
		placeValue = place.String
	}
	base := []jsonField{{"userid", user}, {"username", username}, {"species", species}, {"weight_g", weight},
		{"place", placeValue}, {"awarded_at", awardedAt}, {"fish_guid", hex.EncodeToString(guid)}, {"caught_at", awardedAt}}
	var grade, rarity sql.NullInt64
	var bait sql.NullString
	var caughtAt sql.NullFloat64
	err = tx.QueryRow(`SELECT caught_at,grade,rarity,bait FROM catch_history WHERE userid=? AND guid=?
        AND replace(species,'.','_')=? AND weight_g=?`, user, guid, strings.ReplaceAll(species, ".", "_"), weight).Scan(&caughtAt, &grade, &rarity, &bait)
	history := err == nil
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return err
	}
	if history {
		nullInt := func(v sql.NullInt64) any {
			if v.Valid {
				return v.Int64
			}
			return nil
		}
		var baitValue any
		if bait.Valid {
			baitValue = bait.String
		}
		base = append(base, jsonField{"grade", nullInt(grade)}, jsonField{"rarity", nullInt(rarity)}, jsonField{"bait", baitValue})
		if caughtAt.Valid && caughtAt.Float64 >= 0 && caughtAt.Float64 < math.MaxInt64 && !math.IsInf(caughtAt.Float64, 0) {
			base[7].value = pyFloat(caughtAt.Float64)
		}
	}
	var events [][]jsonField
	for _, kind := range []string{"personal", "weekly", "pond", "absolute"} {
		if kind != "personal" && rowid <= cutoff {
			continue
		}
		if kind == "pond" && !knownNoticePlaces(filepath.Dir(s.catalog.dir))[place.String] {
			continue
		}
		if previous := before[kind+"_g"]; weight > previous {
			events = append(events, append(append([]jsonField{}, base...), jsonField{"kind", kind}, jsonField{"previous_weight_g", previous}))
		}
	}
	if history && grade.Valid && (grade.Int64 == 3 || grade.Int64 == 4) {
		kind := map[int64]string{3: "trophy", 4: "super"}[grade.Int64]
		events = append(events, append(append([]jsonField{}, base...), jsonField{"kind", kind}))
	}
	var b bytes.Buffer
	b.WriteByte('[')
	for i, e := range events {
		if i > 0 {
			b.WriteByte(',')
		}
		orderedJSON(&b, e)
	}
	b.WriteByte(']')
	_, err = tx.Exec("INSERT INTO catch_record_notifications(userid,guid,catch_rowid,events_json) VALUES(?,?,?,?)", user, guid, rowid, b.String())
	return err
}

type recordEvent struct {
	Kind     string  `json:"kind"`
	UserID   int64   `json:"userid"`
	Species  string  `json:"species"`
	WeightG  int64   `json:"weight_g"`
	Place    *string `json:"place"`
	CaughtAt float64 `json:"caught_at"`
}

// claimRecordNotices consumes the committed events of one catch once.
func (s *service) claimRecordNotices(user int64, guid []byte) ([]recordEvent, error) {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	var raw string
	err = tx.QueryRow(`SELECT n.events_json FROM catch_record_notifications n
        JOIN catch_xp_awards a ON a.userid=n.userid AND a.guid=n.guid AND a.rowid=n.catch_rowid
        JOIN accounts u ON u.userid=a.userid WHERE n.userid=? AND n.guid=? AND n.claimed_at IS NULL`, user, guid).Scan(&raw)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var events []recordEvent
	if err = json.Unmarshal([]byte(raw), &events); err != nil {
		return nil, err
	}
	now := time.Now()
	if _, err = tx.Exec("UPDATE catch_record_notifications SET claimed_at=? WHERE userid=? AND guid=?",
		float64(now.UnixNano())/1e9, user, guid); err != nil {
		return nil, err
	}
	return events, tx.Commit()
}

// recordNotice is chat.record_notice for a public kind: a 24/27 push of the
// native localized template with the species and weight properties.
func recordNotice(e recordEvent) ([]byte, error) {
	kind, ok := recordNoticeKinds[e.Kind]
	if !ok || e.WeightG <= 0 || e.WeightG > math.MaxInt32 || e.UserID <= 0 || e.UserID > math.MaxInt32 {
		return nil, errors.New("invalid record notice")
	}
	species := wireSpeciesID(e.Species)
	if len(species) > 254 {
		return nil, errors.New("invalid record notice species")
	}
	msg := append(object(401), kind, 0xff, 0xff)
	msg = le.AppendUint32(msg, uint32(e.UserID))
	msg = le.AppendUint64(msg, uint64(int64((e.CaughtAt+11644473600)*10_000_000)))
	msg = append(msg, 3, 3, '1', '3', '5', 2, 0)
	msg = append(msg, object(400)...)
	msg = append(append(msg, 1, 0x14, byte(len(species))), species...)
	msg = append(msg, object(400)...)
	msg = le.AppendUint32(append(msg, 2, 0x10), uint32(e.WeightG))
	out := append([]byte{3, 3, '5', '2', '4', 3, 0}, msg...)
	return append(out, 0x14, 0, 0x10, 0, 0, 0, 0, 1), nil
}

// publishRecordNotices broadcasts this catch's public records after commit:
// waterbody records and trophies to that waterbody, the rest to everyone.
func (s *service) publishRecordNotices(user int64, guid []byte) {
	events, err := s.claimRecordNotices(user, guid)
	if err != nil {
		log.Printf("领取鱼获纪录通知失败 userid=%d: %v", user, err)
		return
	}
	for _, e := range events {
		if e.Kind == "personal" {
			continue
		}
		local := e.Kind == "pond" || e.Kind == "trophy" || e.Kind == "super"
		if local && (e.Place == nil || *e.Place == "") {
			continue
		}
		payload, err := recordNotice(e)
		if err != nil {
			log.Printf("鱼获纪录通知失败 kind=%s userid=%d: %v", e.Kind, user, err)
			continue
		}
		place := ""
		if local {
			place = *e.Place
		}
		s.online.broadcast(s, 24, 27, payload, place)
	}
}

// onlineHub lists the open realtime connections for server broadcasts.
type onlineHub struct {
	mu    sync.Mutex
	conns map[*rtConn]int64
}

func (h *onlineHub) add(c *rtConn, user int64) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.conns == nil {
		h.conns = map[*rtConn]int64{}
	}
	h.conns[c] = user
}

func (h *onlineHub) remove(c *rtConn) {
	h.mu.Lock()
	defer h.mu.Unlock()
	delete(h.conns, c)
}

// broadcast pushes to every connection, or only to players on place.
func (h *onlineHub) broadcast(s *service, main, sub byte, payload []byte, place string) int {
	h.mu.Lock()
	targets := make(map[*rtConn]int64, len(h.conns))
	for c, u := range h.conns {
		targets[c] = u
	}
	h.mu.Unlock()
	sent := 0
	for c, u := range targets {
		if place != "" && s.currentPlace(u) != place {
			continue
		}
		if c.push(main, sub, bytes.Clone(payload)) == nil {
			sent++
		}
	}
	return sent
}
