package main

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"log"
	"time"
)

// Leaderboard awards (rf4state.rankingawards): closed UTC weeks give each
// species' leader a weekly medal, closed years the top three an annual
// record. Each award item is a lifetime identity. Missed periods after
// downtime are settled in order.

const rankingCursorSchema = `CREATE TABLE IF NOT EXISTS ranking_award_cursor(board TEXT PRIMARY KEY,next_start INTEGER NOT NULL);`

func weekStart(t time.Time) time.Time {
	t = time.Date(t.Year(), t.Month(), t.Day(), 0, 0, 0, 0, time.UTC)
	return t.AddDate(0, 0, -((int(t.Weekday()) + 6) % 7))
}

func yearStart(t time.Time) time.Time { return time.Date(t.Year(), 1, 1, 0, 0, 0, 0, time.UTC) }

// settleBoard is _settle_period over rankings.board's standings.
func settleBoard(tx *sql.Tx, cutoff int64, board string, since, until int64, perSpecies int) error {
	rows, err := tx.Query(`WITH eligible AS (
        SELECT c.userid,c.guid,replace(c.species,'.','_') AS species,c.weight_g,c.awarded_at AS caught_at,
            ROW_NUMBER() OVER (PARTITION BY replace(c.species,'.','_'),c.userid ORDER BY c.weight_g DESC,c.awarded_at ASC,c.guid ASC) AS personal
        FROM catch_xp_awards c JOIN accounts a ON a.userid=c.userid
        WHERE c.weight_g>0 AND length(c.guid)=16 AND c.rowid>? AND c.awarded_at>=? AND c.awarded_at<?
    ), standings AS (
        SELECT *,ROW_NUMBER() OVER (PARTITION BY species ORDER BY weight_g DESC,caught_at ASC,userid ASC,guid ASC) AS rank
        FROM eligible WHERE personal=1
    ) SELECT rank,userid FROM standings WHERE rank<=? ORDER BY species,rank`, cutoff, since, until, perSpecies)
	if err != nil {
		return err
	}
	type winner struct{ rank, user int64 }
	var list []winner
	for rows.Next() {
		var w winner
		if err = rows.Scan(&w.rank, &w.user); err != nil {
			rows.Close()
			return err
		}
		list = append(list, w)
	}
	rows.Close()
	for _, w := range list {
		item := "weekly_medal_1"
		if board != "weekly" {
			item = fmt.Sprintf("ann_rec_%d", w.rank)
		}
		var held int
		err := tx.QueryRow(`SELECT 1 FROM profile_awards WHERE userid=? AND item_id=?
            UNION ALL SELECT 1 FROM inventory WHERE userid=? AND item_id=? AND count>0 LIMIT 1`, w.user, item, w.user, item).Scan(&held)
		if err == nil {
			continue
		}
		if !errors.Is(err, sql.ErrNoRows) {
			return err
		}
		key := "ranking:" + item
		if _, err = tx.Exec(`INSERT OR IGNORE INTO profile_awards(userid,award_key,guid,item_id,awarded_at,source,position) VALUES(?,?,?,?,?,'ranking',?)`,
			w.user, key, uuid5URL(fmt.Sprintf("rf4:profile-award:%d:%s", w.user, key)), item, until, w.rank); err != nil {
			return err
		}
	}
	return nil
}

// settleRankingAwards is rankingawards.settle.
func (s *service) settleRankingAwards(now int64) error {
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	cursors := map[string]int64{}
	rows, err := tx.Query("SELECT board,next_start FROM ranking_award_cursor")
	if err != nil {
		return err
	}
	for rows.Next() {
		var b string
		var n int64
		if err = rows.Scan(&b, &n); err != nil {
			rows.Close()
			return err
		}
		cursors[b] = n
	}
	rows.Close()
	var cutoff int64
	if err = tx.QueryRow("SELECT after_rowid FROM record_epoch WHERE name='v1'").Scan(&cutoff); err != nil {
		return err
	}
	_, weekly := cursors["weekly"]
	_, absolute := cursors["absolute"]
	var first time.Time
	if !weekly || !absolute {
		var at sql.NullFloat64
		if err = tx.QueryRow("SELECT MIN(awarded_at) FROM catch_xp_awards WHERE rowid>? AND awarded_at BETWEEN 1 AND ? AND weight_g>0", cutoff, now).Scan(&at); err != nil {
			return err
		}
		if !at.Valid {
			return nil
		}
		first = time.Unix(int64(at.Float64), 0).UTC()
	}
	ready := time.Unix(now-60, 0).UTC()
	for _, b := range []struct {
		name  string
		floor func(time.Time) time.Time
		per   int
	}{{"weekly", weekStart, 1}, {"absolute", yearStart, 3}} {
		cursor, ok := cursors[b.name]
		start := b.floor(first)
		if ok {
			start = time.Unix(cursor, 0).UTC()
		}
		boundary := b.floor(ready)
		for start.Before(boundary) {
			end := start.AddDate(0, 0, 7)
			if b.name != "weekly" {
				end = start.AddDate(1, 0, 0)
			}
			if err = settleBoard(tx, cutoff, b.name, start.Unix(), end.Unix(), b.per); err != nil {
				return err
			}
			start = end
		}
		if !ok || cursor != start.Unix() {
			if _, err = tx.Exec("INSERT OR REPLACE INTO ranking_award_cursor VALUES(?,?)", b.name, start.Unix()); err != nil {
				return err
			}
		}
	}
	return tx.Commit()
}

// settleRankingsLoop retries the settlement every minute until ctx ends.
func (s *service) settleRankingsLoop(ctx context.Context) {
	for {
		if err := s.settleRankingAwards(time.Now().Unix()); err != nil {
			log.Printf("榜单奖赏结算失败，将在下一轮重试：%v", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(time.Minute):
		}
	}
}
