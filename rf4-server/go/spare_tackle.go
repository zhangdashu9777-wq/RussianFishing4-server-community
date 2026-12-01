package main

import (
	"database/sql"
	"encoding/hex"
	"errors"
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"
)

// Spare tackle (3/14 float, 3/15 spin; rf4state.sparetackle): the
// management office hands out an assembled rod once an hour per kind.

const spareSchema = `CREATE TABLE IF NOT EXISTS spare_tackle_claims(id INTEGER PRIMARY KEY AUTOINCREMENT,userid INTEGER NOT NULL,
    kind TEXT NOT NULL,request_id TEXT,claimed_at REAL NOT NULL,rod_guid BLOB NOT NULL,entries_json TEXT NOT NULL,rig_json TEXT NOT NULL,
    UNIQUE(userid,request_id));
    CREATE INDEX IF NOT EXISTS idx_spare_tackle_account_kind ON spare_tackle_claims(userid,kind,id);`

const spareCooldown = 3600

type spareEntry struct {
	slot, item string
	count      int64
}

type spareComp struct {
	class int
	slot  string
	pos   int
}

// sparePreset is sparetackle.preset: a new rod rigged with its pieces.
func sparePreset(kind, bait string) ([]spareEntry, int, string, string, string, []spareComp) {
	if kind == "float" {
		return []spareEntry{{"rod", "surv_rod", 1}, {"line", "surv_f_line", 100}, {"bob", "surv_bob", 1}, {"hook", "surv_hook", 1},
				{"sinkers", "surv_sinkers", 50}, {"bait", bait, 1}, {"spare_bait", bait, 29}},
			1, "rig_FloatSimple", "line", "", []spareComp{{28, "bob", 125}, {12, "hook", 250}, {27, "bait", 350}}
	}
	return []spareEntry{{"rod", "old_spinrod", 1}, {"line", "surv_f_line", 100}, {"reel", "old_spinreel", 1}, {"lure", "old_spinnerlure", 1}},
		5, "rig_Lure", "line", "reel", []spareComp{{17, "lure", 300}}
}

// claimSpareTackle grants the kit and returns the rod and every new GUID.
func (s *service) claimSpareTackle(user int64, sub byte, args []byte, now time.Time) ([]byte, [][]byte, error) {
	if !noArguments(args) {
		return nil, nil, errors.New("备用渔具领取参数无效，请重新打开管理处。")
	}
	kind := "float"
	if sub == 15 {
		kind = "spin"
	}
	instant := float64(now.UnixNano()) / 1e9
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	var bait string
	if err = tx.QueryRow("SELECT starter_bait FROM accounts WHERE userid=?", user).Scan(&bait); err != nil {
		return nil, nil, err
	}
	if bait != "bloodworm" {
		bait = "worm_01"
	}
	var last sql.NullFloat64
	if err = tx.QueryRow("SELECT claimed_at FROM spare_tackle_claims WHERE userid=? AND kind=? ORDER BY id DESC LIMIT 1", user, kind).Scan(&last); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return nil, nil, err
	}
	if last.Valid {
		if remaining := max(0, int64(math.Ceil(last.Float64+spareCooldown-instant))); remaining > 0 {
			return nil, nil, fmt.Errorf("这类备用渔具已经领取，请约 %d 分钟后再领取。", max(1, (remaining+59)/60))
		}
	}
	failed := errors.New("备用渔具领取失败，本次未消耗领取机会，请稍后重试。")
	entries, rigType, rigName, lineSlot, reelSlot, comps := sparePreset(kind, bait)
	guids := map[string][]byte{}
	var all [][]byte
	var saved []string
	for _, e := range entries {
		if s.catalog.backpack.Factory[e.item] == nil {
			return nil, nil, failed
		}
		g := randomBytes(16)
		guids[e.slot] = g
		all = append(all, g)
		if _, err = tx.Exec("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,0,?,?)", user, g, e.item, e.count, int64(instant)); err != nil {
			return nil, nil, err
		}
		saved = append(saved, `{"slot": `+pyJSON(e.slot)+`, "item_id": `+pyJSON(e.item)+`, "count": `+strconv.FormatInt(e.count, 10)+`, "guid": "`+hex.EncodeToString(g)+`"}`)
	}
	var compJSON []string
	for _, c := range comps {
		compJSON = append(compJSON, "["+strconv.Itoa(c.class)+`, "`+hex.EncodeToString(guids[c.slot])+`", `+strconv.Itoa(c.pos)+"]")
	}
	comp := "[" + strings.Join(compJSON, ", ") + "]"
	line := `"` + hex.EncodeToString(guids[lineSlot]) + `"`
	reel := "null"
	if reelSlot != "" {
		reel = `"` + hex.EncodeToString(guids[reelSlot]) + `"`
	}
	rod := guids["rod"]
	if _, err = tx.Exec(`INSERT INTO rod_rigs(userid,rod_guid,rig_type,rig_name,comps,extra,at) VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(userid,rod_guid) DO UPDATE SET rig_type=excluded.rig_type,rig_name=excluded.rig_name,comps=excluded.comps,extra=excluded.extra,at=excluded.at`,
		user, rod, rigType, rigName, comp, `{"line": `+line+`, "reel": `+reel+"}", now.Unix()); err != nil {
		return nil, nil, err
	}
	rig := `{"type": ` + strconv.Itoa(rigType) + `, "name": ` + pyJSON(rigName) + `, "line": ` + line + `, "reel": ` + reel + `, "comps": ` + comp + "}"
	if _, err = tx.Exec("INSERT INTO spare_tackle_claims(userid,kind,request_id,claimed_at,rod_guid,entries_json,rig_json) VALUES(?,?,NULL,?,?,?,?)",
		user, kind, instant, rod, "["+strings.Join(saved, ", ")+"]", rig); err != nil {
		return nil, nil, err
	}
	// Every piece must render before the claim commits.
	if _, err = s.parentedElements(tx, user, func() []string {
		var out []string
		for _, g := range all {
			out = append(out, string(g))
		}
		return out
	}()); err != nil {
		return nil, nil, failed
	}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	if kind == "float" {
		// Delivery has committed; a later backpack read retries the merge.
		if tx, err := s.accounts.db.Begin(); err == nil {
			if s.prepareBaits(tx, user, bait) == nil {
				_ = tx.Commit()
			}
			tx.Rollback()
		}
	}
	return []byte{0}, all, nil
}

// pushLater re-sends the GUIDs' elements twice, around the window in which
// a rebuilding backpack drops 4/22.
func (s *service) pushLater(rt *rtConn, user int64, guids [][]byte, waits ...time.Duration) {
	var keys []string
	for _, g := range guids {
		keys = append(keys, string(g))
	}
	for _, wait := range waits {
		select {
		case <-rt.done:
			return
		case <-time.After(wait):
		}
		tx, err := s.accounts.db.Begin()
		if err != nil {
			return
		}
		push, err := s.elementsPush(tx, user, keys)
		tx.Rollback()
		if err != nil || rt.push(push.main, push.sub, push.payload) != nil {
			return
		}
	}
}
