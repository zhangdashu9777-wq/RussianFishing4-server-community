package main

import (
	"bytes"
	"database/sql"
	"errors"
	"math"
	"sync"
	"time"
)

// profileStats writes this account's activity (DTO322), trophy count and
// Happy Hour widget (DTO745) into a DTO307 template, as the baseline's
// playerrecords.inject_profile, build_profile(trophies=) and
// inject_happy_hour do. b is the template before its nickname is expanded.
func profileStats(tx *sql.Tx, user int64, level int, premiumUntil int64, b []byte, now time.Time) ([]byte, error) {
	const activityLen = 5 + 4*4 + 1 + 3*4
	at := bytes.Index(b[70:], object(322))
	if at < 0 || 70+at+activityLen+7 > len(b) || b[70+at+5+16] != 0 {
		return nil, errors.New("unexpected profile activity template")
	}
	at += 70
	activity, online, err := activityObject(tx, user, level)
	if err != nil {
		return nil, err
	}
	clamp := func(v int64) uint32 { return uint32(min(max(v, 0), math.MaxInt32)) }
	out := append(append(append([]byte{}, b[:at]...), activity...), b[at+activityLen:]...)
	var trophies int64
	if err = tx.QueryRow("SELECT count(*) FROM catch_history WHERE userid=? AND grade IN (3,4)", user).Scan(&trophies); err != nil {
		return nil, err
	}
	le.PutUint32(out[at+len(activity)+3:], clamp(trophies))
	widget := bytes.Index(out[at+len(activity):], []byte{1, 0xe9, 2, 0, 0})
	if widget < 0 || at+len(activity)+widget+18 > len(out) {
		return nil, errors.New("unexpected profile happy hour template")
	}
	widget += at + len(activity)
	stamp := now.Unix()
	activated, remaining, err := happyHourStatus(tx, user, stamp)
	if err != nil {
		return nil, err
	}
	premium := premiumUntil > stamp
	state, minutes, end := byte(0), int64(0), int64(0)
	switch {
	case !premium:
	case activated && remaining > 0:
		// Game minutes from the online clock, which the client's widget subtracts.
		state, minutes = 3, int64(math.RoundToEven(float64(remaining+max(0, online))*24/60))
		end = (stamp + remaining + 11644473600) * 10000000
	case activated:
		state = 4
	default:
		state = 1
	}
	out[widget+5] = state
	le.PutUint32(out[widget+6:], clamp(minutes))
	le.PutUint64(out[widget+10:], uint64(end))
	return out, nil
}

// activityObject is playerrecords.activity_object (DTO322): game minutes,
// broken gear, the record cast and orders. It also returns the online
// seconds behind the game minutes.
func activityObject(tx *sql.Tx, user int64, level int) ([]byte, int64, error) {
	var online, broken, reels, orders, played, won int64
	var dist float64
	var rodID, reelID sql.NullString
	var rodType, reelType int
	err := tx.QueryRow(`SELECT online_seconds,broken_rods,broken_reels,cafe_orders,competitions_played,competitions_won,
        cast_distance_m,cast_rod_id,cast_reel_id,cast_rod_type,cast_reel_type FROM player_activity WHERE userid=?`, user).Scan(
		&online, &broken, &reels, &orders, &played, &won, &dist, &rodID, &reelID, &rodType, &reelType)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return nil, 0, err
	}
	clamp := func(v int64) uint32 { return uint32(min(max(v, 0), math.MaxInt32)) }
	activity := le.AppendUint32(object(322), clamp(online*24/60))
	activity = le.AppendUint32(activity, clamp(max(16, int64(level))))
	activity = le.AppendUint32(activity, clamp(broken))
	activity = le.AppendUint32(activity, clamp(reels))
	if dist != 0 && rodID.Valid && rodID.String != "" {
		activity = append(le.AppendUint32(append(activity, object(315)...), math.Float32bits(float32(dist))), byte(rodType))
		activity = str8(activity, rodID)
		activity = str8(append(activity, byte(reelType)), reelID)
	} else {
		activity = append(activity, 0)
	}
	for _, v := range []int64{orders, played, won} {
		activity = le.AppendUint32(activity, clamp(v))
	}
	return activity, online, nil
}

// onlineClock is progression's shared per-account online clock: every open
// connection of an account adds its elapsed time to player_activity once.
type onlineClock struct {
	mu    sync.Mutex
	users map[int64]*onlineState
}

type onlineState struct {
	sessions int
	last     int64
}

func (s *service) accrueOnline(user, from, now int64) error {
	if now <= from {
		return nil
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	// Drinks only run down while their drinker is online.
	if err = elapseDrinks(tx, user, now-from); err != nil {
		return err
	}
	// So do boat and quad ticket terms.
	if err = elapseTickets(tx, user, now-from); err != nil {
		return err
	}
	if _, err = tx.Exec(`INSERT INTO player_activity(userid,online_seconds) VALUES(?,?)
        ON CONFLICT(userid) DO UPDATE SET online_seconds=online_seconds+excluded.online_seconds`, user, now-from); err != nil {
		return err
	}
	return tx.Commit()
}

func (s *service) sessionOpen(user int64) {
	c := &s.clock
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.users == nil {
		c.users = map[int64]*onlineState{}
	}
	now := time.Now().Unix()
	st := c.users[user]
	if st == nil {
		st = &onlineState{last: now}
		c.users[user] = st
	}
	logActivity(s.accrueOnline(user, st.last, now), "在线时长", user)
	st.last = max(st.last, now)
	st.sessions++
}

// sessionTouch persists elapsed online time, before a catch and at close.
func (s *service) sessionTouch(user int64) {
	c := &s.clock
	c.mu.Lock()
	defer c.mu.Unlock()
	if st := c.users[user]; st != nil {
		now := time.Now().Unix()
		logActivity(s.accrueOnline(user, st.last, now), "在线时长", user)
		st.last = max(st.last, now)
	}
}

func (s *service) sessionClose(user int64) {
	s.sessionTouch(user)
	c := &s.clock
	c.mu.Lock()
	defer c.mu.Unlock()
	if st := c.users[user]; st != nil {
		if st.sessions--; st.sessions <= 0 {
			delete(c.users, user)
		}
	}
}
