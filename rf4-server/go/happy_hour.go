package main

import (
	"database/sql"
	"errors"
	"os"
	"strconv"
	"time"
)

const happyHourSchema = `CREATE TABLE IF NOT EXISTS xp_happy_hour(userid INTEGER NOT NULL,utc_day INTEGER NOT NULL,
    activated INTEGER NOT NULL DEFAULT 0,used_seconds INTEGER NOT NULL DEFAULT 0,activated_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(userid,utc_day));`

// happyHourSeconds is the daily premium Happy Hour length (RF4_HAPPY_HOUR_SECONDS).
func happyHourSeconds() int64 {
	if v, err := strconv.ParseInt(os.Getenv("RF4_HAPPY_HOUR_SECONDS"), 10, 64); err == nil {
		return max(1, v)
	}
	return 86400
}

// happyHourActive reports whether today's Happy Hour is running.
func happyHourActive(tx *sql.Tx, user, now int64) (bool, error) {
	_, remaining, err := happyHourStatus(tx, user, now)
	return remaining > 0, err
}

// happyHourStatus is progression._hh_status: today's activated window runs
// from its start for the configured length, cut at 24:00 UTC.
func happyHourStatus(tx *sql.Tx, user, now int64) (activated bool, remaining int64, err error) {
	day := now / 86400
	var flag, used, start int64
	err = tx.QueryRow("SELECT activated,used_seconds,activated_at FROM xp_happy_hour WHERE userid=? AND utc_day=?", user, day).Scan(&flag, &used, &start)
	if errors.Is(err, sql.ErrNoRows) || err == nil && flag == 0 {
		return false, 0, nil
	}
	if err != nil {
		return false, 0, err
	}
	length := happyHourSeconds()
	if start <= 0 {
		// Legacy rows have no start; anchor their remaining time once.
		start = max(1, now-min(length, max(0, used)))
		if _, err = tx.Exec("UPDATE xp_happy_hour SET activated_at=? WHERE userid=? AND utc_day=? AND activated_at=0", start, user, day); err != nil {
			return false, 0, err
		}
	}
	end := min(start+length, (day+1)*86400)
	return true, max(0, end-max(start, now)), nil
}

// activateHappyHour is progression.activate_happy_hour on a cast: a premium
// account starts today's Happy Hour; a second activation keeps its start.
func (s *service) activateHappyHour(user int64, now time.Time) error {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if err = activateHappyHourTx(tx, user, now.Unix()); err != nil {
		return err
	}
	return tx.Commit()
}
