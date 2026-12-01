package main

import (
	"database/sql"
	"encoding/json"
	"errors"
	"math"
	"strings"
	"time"
)

type catchRow struct {
	id, place, resident, bait string
	grams                     int64
	length, caught            float64
	pending                   bool
}

func ownedCatch(tx *sql.Tx, user int64, guid []byte) (catchRow, error) {
	var f catchRow
	err := tx.QueryRow(`SELECT system_id,coalesce(place,''),weight_g,length_m,coalesce(caught_at,0),coalesce(namedfish_id,''),coalesce(bait,''),0 FROM corf WHERE userid=? AND guid=?
        UNION ALL SELECT system_id,coalesce(place,''),weight_g,length_m,coalesce(caught_at,0),coalesce(namedfish_id,''),coalesce(bait,''),1 FROM catch_pending WHERE userid=? AND guid=? LIMIT 1`, user, guid, user, guid).Scan(&f.id, &f.place, &f.grams, &f.length, &f.caught, &f.resident, &f.bait, &f.pending)
	return f, err
}
func (f catchRow) quote(rules *economy, current string, now float64) (int64, bool) {
	if current == "" {
		current = f.place
	}
	return rules.quote(strings.TrimSpace(current), f.id, f.grams, f.caught, now)
}

type serverPush struct {
	main, sub byte
	payload   []byte
}

func walletPush(balance, gold int64) serverPush {
	wallet := le.AppendUint32([]byte{3, 3, '5', '2', '4', 1, 0, 1}, 324)
	wallet = le.AppendUint64(wallet, uint64(balance))
	wallet = le.AppendUint64(wallet, uint64(gold))
	return serverPush{2, 3, append(wallet, 1)}
}

func (m *fishMarket) claimResident(tx *sql.Tx, user int64, f catchRow) (bool, error) {
	if !f.pending || f.resident == "" {
		return true, nil
	}
	var count int64
	var history string
	err := tx.QueryRow("SELECT caught_count,history FROM named_fish WHERE id=? AND place=? AND system_id=? AND active=1", f.resident, f.place, f.id).Scan(&count, &history)
	if err == sql.ErrNoRows {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	rules, err := m.residentRules()
	if err != nil {
		return false, err
	}
	raw, err := residentHistory(history, count, user, f, rules.Limit)
	if err != nil {
		return false, err
	}
	result, err := tx.Exec("UPDATE named_fish SET active=0,history=? WHERE id=? AND active=1", string(raw), f.resident)
	if err != nil {
		return false, err
	}
	n, err := result.RowsAffected()
	return n == 1, err
}

func (s *service) sell(user int64, args []byte) ([]byte, []serverPush, error) {
	guids := marketGUIDs(args)
	out := le.AppendUint16([]byte{3, 3, '1', '1', '2'}, uint16(len(guids)))
	if len(guids) == 0 {
		return out, nil, nil
	}
	rules, err := s.catalog.market.load()
	if err != nil {
		return nil, nil, err
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	var current string
	var balance, gold int64
	err = tx.QueryRow(`SELECT money,gold,coalesce((SELECT place FROM last_place WHERE userid=a.userid),'') FROM accounts a WHERE userid=?`, user).Scan(&balance, &gold, &current)
	if err != nil {
		return nil, nil, err
	}
	var total int64
	var sold [][]byte
	now := float64(time.Now().UnixMilli()) / 1000
	for _, guid := range guids {
		f, e := ownedCatch(tx, user, guid)
		var cents int64
		code := byte(1)
		if e != nil && e != sql.ErrNoRows {
			return nil, nil, e
		}
		if e == nil {
			cents, _ = f.quote(rules, current, now)
			code = 2
			if cents > 0 {
				taken, e := s.catalog.market.claimResident(tx, user, f)
				if e != nil {
					return nil, nil, e
				}
				if taken {
					if cents > math.MaxInt64-total {
						return nil, nil, errors.New("sale amount overflow")
					}
					if _, e = tx.Exec("INSERT OR IGNORE INTO catch_dispositions(userid,guid,action,namedfish_id) VALUES(?,?,'sale',nullif(?,''))", user, guid, f.resident); e != nil {
						return nil, nil, e
					}
					for _, table := range []string{"corf", "catch_pending"} {
						if _, e = tx.Exec("DELETE FROM "+table+" WHERE userid=? AND guid=?", user, guid); e != nil {
							return nil, nil, e
						}
					}
					total += cents
					sold = append(sold, guid)
					code = 0
				} else {
					cents = 0
					code = 1
				}
			}
		}
		out = le.AppendUint32(append(out, 1), 303)
		out = append(out, guid...)
		out = le.AppendUint64(out, uint64(cents))
		out = append(out, code)
	}
	var pushes []serverPush
	if total > 0 {
		if balance > math.MaxInt64-total {
			return nil, nil, errors.New("wallet overflow")
		}
		balance += total
		if _, err = tx.Exec("UPDATE accounts SET money=? WHERE userid=?", balance, user); err != nil {
			return nil, nil, err
		}
		removed := le.AppendUint16([]byte{3, 3, '5', '2', '4', 1, 0, 6}, uint16(len(sold)))
		for _, g := range sold {
			removed = append(removed, g...)
		}
		pushes = []serverPush{walletPush(balance, gold), {4, 21, append(removed, 1)}}
	}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	return out, pushes, nil
}

func residentHistory(history string, count, user int64, f catchRow, limit int) ([]byte, error) {
	var entries []json.RawMessage
	if err := json.Unmarshal([]byte(history), &entries); err != nil {
		return nil, err
	}
	stamp := f.caught
	if stamp == 0 {
		stamp = float64(time.Now().UnixMilli()) / 1000
	}
	entry, err := json.Marshal(map[string]any{"id": count + 1, "userid": user, "catched": int64(stamp*1e7) + 621355968000000000, "weight": float64(f.grams) / 1000, "length": math.RoundToEven(f.length*1e6) / 1e6, "baitID": f.bait})
	if err != nil {
		return nil, err
	}
	entries = append(entries, entry)
	if len(entries) > limit {
		entries = entries[len(entries)-limit:]
	}
	return json.Marshal(entries)
}
