package main

import (
	"database/sql"
	"errors"
	"sync"
	"time"
)

// Campfire materials (CampFire.FIREWOOD_SYSTEMID / MATCHES_SYSTEMID) and the
// burn time the client compares in .NET minutes.
const (
	campfireWood    = "woodstack"
	campfireMatches = "matches"
	campfireMinutes = 120
	campfireDedup   = 10.0
)

var campfires struct {
	mu  sync.Mutex
	lit map[int64][2]float64 // user -> (lit at, deadline)
}

// campfireDeadline is handlers.campfire_deadline: now plus the burn time.
func campfireDeadline(now time.Time) int32 {
	ticks := (unixSeconds(now) + 62135596800) * 10_000_000
	return int32(int64(ticks*1.6666666666666667e-09 + campfireMinutes))
}

// campfireReply is DTO802: the deadline followed by the 800 item arrays.
func campfireReply(deadline int32, added [][]byte, removed [][]byte) []byte {
	out := le.AppendUint32(object(802), uint32(deadline))
	if len(added) > 0 {
		out = append(out, array61(added)...)
	} else {
		out = append(out, 0)
	}
	out = append(out, 0)
	if len(removed) == 0 {
		return append(out, 0)
	}
	out = le.AppendUint16(append(out, 6), uint16(len(removed)))
	for _, g := range removed {
		out = append(out, g...)
	}
	return out
}

// igniteCampfire handles 3/11: one firewood and one match light a campfire.
// A retransmission within 10 seconds returns the same deadline unspent.
func (s *service) igniteCampfire(user int64, now time.Time) ([]byte, []serverPush, error) {
	t := unixSeconds(now)
	campfires.mu.Lock()
	if last, ok := campfires.lit[user]; ok && t-last[0] < campfireDedup {
		campfires.mu.Unlock()
		return campfireReply(int32(last[1]), nil, nil), nil, nil
	}
	campfires.mu.Unlock()
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	guids := map[string][]byte{}
	for _, sid := range []string{campfireWood, campfireMatches} {
		var g []byte
		err := tx.QueryRow("SELECT guid FROM inventory WHERE userid=? AND item_id=? ORDER BY id LIMIT 1", user, sid).Scan(&g)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return nil, nil, err
		}
		if g != nil {
			guids[sid] = g
		}
	}
	if len(guids) < 2 {
		return campfireReply(0, nil, nil), nil, nil
	}
	var added, removed [][]byte
	for _, sid := range []string{campfireWood, campfireMatches} {
		g := guids[sid]
		var count int64
		if err := tx.QueryRow("SELECT count FROM inventory WHERE userid=? AND guid=?", user, g).Scan(&count); err != nil {
			return nil, nil, err
		}
		if count-1 <= 0 {
			if _, err := tx.Exec("DELETE FROM inventory WHERE userid=? AND guid=?", user, g); err != nil {
				return nil, nil, err
			}
			removed = append(removed, g)
			continue
		}
		if _, err := tx.Exec("UPDATE inventory SET count=? WHERE userid=? AND guid=?", count-1, user, g); err != nil {
			return nil, nil, err
		}
		items, err := s.readBackpack(tx, user, false)
		if err != nil {
			return nil, nil, err
		}
		el, err := s.inventoryElement(tx, user, packIndex(items)[string(g)], nil, true)
		if err != nil {
			return nil, nil, err
		}
		added = append(added, el)
	}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	deadline := campfireDeadline(now)
	campfires.mu.Lock()
	if campfires.lit == nil {
		campfires.lit = map[int64][2]float64{}
	}
	campfires.lit[user] = [2]float64{t, float64(deadline)}
	campfires.mu.Unlock()
	var pushes []serverPush
	if len(added) > 0 {
		// The 802 arrays do not refresh the backpack; the counts go out as 4/22.
		pushes = append(pushes, itemsPush(added))
	}
	return campfireReply(deadline, added, removed), pushes, nil
}
