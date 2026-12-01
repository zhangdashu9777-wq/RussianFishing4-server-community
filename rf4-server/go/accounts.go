package main

import (
	"crypto/rand"
	"crypto/subtle"
	"database/sql"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"sort"
	"strconv"
	"strings"
	"time"

	_ "modernc.org/sqlite"
)

var newYearGifts = []string{"sweater_ny_2026", "ny_fboots", "ny_mitts", "shovel_ny25"}

type accounts struct {
	db      *sql.DB
	gifts   []string
	classes map[string]int
}

func openAccounts(file, definitions string) (*accounts, error) {
	data, err := os.ReadFile(definitions)
	if err != nil {
		return nil, err
	}
	var items map[string][]json.RawMessage
	if err = json.Unmarshal(data, &items); err != nil {
		return nil, err
	}
	classes := make(map[string]int, len(items))
	var gifts []string
	for id, row := range items {
		if len(row) < 2 {
			return nil, fmt.Errorf("invalid item definition %q", id)
		}
		var cls int
		if err := json.Unmarshal(row[1], &cls); err != nil {
			return nil, err
		}
		classes[id] = cls
		if cls == 40 && id != "papermap_losinoe" && id != "papermap_komar_01" {
			gifts = append(gifts, id)
		}
	}
	sort.Strings(gifts)
	gifts = append(gifts, newYearGifts...)
	db, err := sql.Open("sqlite", file)
	if err != nil {
		return nil, err
	}
	// One connection serializes registration and token rotation in this process.
	db.SetMaxOpenConns(1)
	a := &accounts{db: db, gifts: gifts, classes: classes}
	if err = a.initialize(); err != nil {
		db.Close()
		return nil, err
	}
	return a, nil
}

func (a *accounts) initialize() error {
	if _, err := a.db.Exec("PRAGMA busy_timeout=5000"); err != nil {
		return err
	}
	tx, err := a.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	_, err = tx.Exec(`CREATE TABLE IF NOT EXISTS accounts(
        id INTEGER PRIMARY KEY AUTOINCREMENT, userid INTEGER UNIQUE, name TEXT UNIQUE NOT NULL,
        level INTEGER NOT NULL DEFAULT 1, exp INTEGER NOT NULL DEFAULT 0, money INTEGER NOT NULL DEFAULT 5000,
        created_at INTEGER NOT NULL,last_login INTEGER,steam_id TEXT);
        CREATE TABLE IF NOT EXISTS inventory(id INTEGER PRIMARY KEY AUTOINCREMENT,userid INTEGER NOT NULL,
        guid BLOB NOT NULL,item_id TEXT NOT NULL,price INTEGER NOT NULL DEFAULT 0,bought_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS inventory_template_baits(userid INTEGER NOT NULL,guid BLOB NOT NULL,PRIMARY KEY(userid,guid));
        CREATE TABLE IF NOT EXISTS inventory_merges(userid INTEGER NOT NULL,source BLOB NOT NULL,target BLOB NOT NULL,PRIMARY KEY(userid,source));
        CREATE TABLE IF NOT EXISTS discarded(userid INTEGER NOT NULL,guid BLOB NOT NULL,at INTEGER NOT NULL,PRIMARY KEY(userid,guid));
        CREATE TABLE IF NOT EXISTS template_count(userid INTEGER NOT NULL,guid BLOB NOT NULL,count INTEGER NOT NULL,PRIMARY KEY(userid,guid));
        CREATE TABLE IF NOT EXISTS catch_xp_awards(
        userid INTEGER NOT NULL,
        guid BLOB NOT NULL CHECK(length(guid)=16),
        species TEXT NOT NULL,
        weight_g INTEGER NOT NULL,
        xp INTEGER NOT NULL,
        total_after INTEGER NOT NULL,
        level_after INTEGER NOT NULL,
        breakdown_json TEXT NOT NULL,
        place TEXT,
        awarded_at INTEGER NOT NULL,
        PRIMARY KEY(userid, guid)
    );
        CREATE TABLE IF NOT EXISTS catch_history(
        userid INTEGER NOT NULL,
        guid BLOB NOT NULL CHECK(length(guid)=16),
        species TEXT NOT NULL,
        weight_g INTEGER NOT NULL CHECK(weight_g>0),
        length_m REAL CHECK(length_m>0),
        grade INTEGER CHECK(grade BETWEEN 1 AND 4),
        rarity INTEGER CHECK(rarity BETWEEN 0 AND 2),
        bait TEXT,place TEXT,
        caught_at REAL CHECK(caught_at>=0),
        xp INTEGER CHECK(xp>=0),
        fishing_method TEXT,
        rod_type INTEGER CHECK(rod_type BETWEEN 0 AND 255),
        rig_type INTEGER CHECK(rig_type BETWEEN 0 AND 255),
        source TEXT NOT NULL,
        PRIMARY KEY(userid,guid)
    );
        CREATE TABLE IF NOT EXISTS ranking_catches(
        userid INTEGER NOT NULL,guid BLOB NOT NULL CHECK(length(guid)=16),
        bait TEXT,fish_size INTEGER,PRIMARY KEY(userid,guid));
        CREATE TABLE IF NOT EXISTS record_epoch(
        name TEXT PRIMARY KEY,
        after_rowid INTEGER NOT NULL CHECK(after_rowid>=0)
    );
        INSERT OR IGNORE INTO record_epoch(name,after_rowid) SELECT 'v1',coalesce(max(rowid),0) FROM catch_xp_awards;
        CREATE INDEX IF NOT EXISTS idx_catchrecords_species ON catch_xp_awards(replace(species,'.','_'),weight_g DESC);
        CREATE TABLE IF NOT EXISTS shop_stock(shelf TEXT NOT NULL,item TEXT NOT NULL,period INTEGER NOT NULL,sold INTEGER NOT NULL,PRIMARY KEY(shelf,item));
        CREATE INDEX IF NOT EXISTS idx_inventory_user ON inventory(userid);
        CREATE TABLE IF NOT EXISTS equipment_slots(userid INTEGER NOT NULL,slot INTEGER NOT NULL,guid BLOB,at INTEGER NOT NULL,PRIMARY KEY(userid,slot));
        CREATE TABLE IF NOT EXISTS held_rod(userid INTEGER PRIMARY KEY,guid BLOB NOT NULL,at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS item_wear(userid INTEGER NOT NULL,owner_guid BLOB NOT NULL,part TEXT NOT NULL,used REAL NOT NULL DEFAULT 0,broken INTEGER NOT NULL DEFAULT 0,at INTEGER NOT NULL,PRIMARY KEY(userid,owner_guid,part));
        CREATE TABLE IF NOT EXISTS schema_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        UPDATE item_wear SET used=used*0.01 WHERE part='reel.brake' AND NOT EXISTS(SELECT 1 FROM schema_meta WHERE key='wear_brake_points_v1');
        INSERT OR IGNORE INTO schema_meta(key,value) VALUES('wear_brake_points_v1','1');
        CREATE TABLE IF NOT EXISTS rod_rigs(userid INTEGER NOT NULL,rod_guid BLOB NOT NULL,rig_type INTEGER NOT NULL DEFAULT 0,rig_name TEXT,comps TEXT NOT NULL DEFAULT '[]',at INTEGER NOT NULL,PRIMARY KEY(userid,rod_guid));
        CREATE TABLE IF NOT EXISTS lure_hooks(userid INTEGER NOT NULL,lure_guid BLOB NOT NULL,slot INTEGER NOT NULL,hook_guid BLOB NOT NULL,hook_item TEXT NOT NULL,at INTEGER NOT NULL,PRIMARY KEY(userid,lure_guid,slot));
        CREATE TABLE IF NOT EXISTS item_part_override(userid INTEGER NOT NULL,owner_guid BLOB NOT NULL,part TEXT NOT NULL,system_id TEXT NOT NULL,at INTEGER NOT NULL,PRIMARY KEY(userid,owner_guid,part));
        CREATE TABLE IF NOT EXISTS skill_points(userid INTEGER NOT NULL,category INTEGER NOT NULL,skill INTEGER NOT NULL,points INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(userid,category,skill));
        CREATE TABLE IF NOT EXISTS skill_state(userid INTEGER NOT NULL,category INTEGER NOT NULL,
        progress REAL NOT NULL DEFAULT 0,PRIMARY KEY(userid,category));
        CREATE TABLE IF NOT EXISTS catch_skill_awards(userid INTEGER NOT NULL,guid BLOB NOT NULL,changes_json TEXT NOT NULL,PRIMARY KEY(userid,guid));
        CREATE TABLE IF NOT EXISTS skill_point_rewards(userid INTEGER NOT NULL,source TEXT NOT NULL,
        reward_key TEXT NOT NULL,points INTEGER NOT NULL CHECK(points>0),awarded_at INTEGER NOT NULL,
        PRIMARY KEY(userid,source,reward_key));
        CREATE TABLE IF NOT EXISTS admin_restrictions(userid INTEGER PRIMARY KEY,banned_until INTEGER NOT NULL DEFAULT 0,
        muted_until INTEGER NOT NULL DEFAULT 0,confined_until INTEGER NOT NULL DEFAULT 0,return_place TEXT,reason TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS last_place(userid INTEGER PRIMARY KEY,place TEXT NOT NULL,at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS travel_ownership(userid INTEGER NOT NULL,place TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('permanent','house')),currency TEXT NOT NULL CHECK(currency IN ('money','gold')),
        price INTEGER NOT NULL CHECK(price>=0),purchased_at INTEGER NOT NULL,PRIMARY KEY(userid,place,kind));
        UPDATE last_place SET place='level_001_lake' WHERE place='level_tutorial';
        CREATE TABLE IF NOT EXISTS xp_entitlements(userid INTEGER PRIMARY KEY,premium_until INTEGER NOT NULL DEFAULT 0,happy_hour_until INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS catch_dispositions(userid INTEGER NOT NULL,guid BLOB NOT NULL,action TEXT NOT NULL,namedfish_id TEXT,PRIMARY KEY(userid,guid));
        CREATE TABLE IF NOT EXISTS named_fish(id TEXT PRIMARY KEY,place TEXT NOT NULL,system_id TEXT NOT NULL,name TEXT NOT NULL,owner_userid INTEGER NOT NULL,
        owner_name TEXT,bait_id TEXT,created_at INTEGER NOT NULL,base_weight_g INTEGER NOT NULL,base_length_m REAL NOT NULL,caught_count INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 1,history TEXT NOT NULL DEFAULT '[]');
        CREATE TABLE IF NOT EXISTS bite_pity(userid INTEGER PRIMARY KEY,count INTEGER NOT NULL DEFAULT 0,star INTEGER NOT NULL DEFAULT 0,
        super INTEGER NOT NULL DEFAULT 0,rare_star INTEGER NOT NULL DEFAULT 0,rare_super INTEGER NOT NULL DEFAULT 0,at INTEGER NOT NULL DEFAULT 0);`)
	if err != nil {
		return err
	}
	if _, err = tx.Exec(cardSchema + qualificationSchema + recordNoticeSchema + happyHourSchema + activitySchema + vitalsSchema + chatSchema + itemFlagSchema + craftSchema + cafeSchema + spareSchema + rankingCursorSchema + competitionSchema + ticketSchema + tourSchema); err != nil {
		return err
	}
	for _, table := range []string{"corf", "catch_pending"} {
		if _, err = tx.Exec("CREATE TABLE IF NOT EXISTS " + table + `(userid INTEGER NOT NULL,guid BLOB NOT NULL,system_id TEXT NOT NULL,
			weight_g INTEGER NOT NULL,length_m REAL NOT NULL,fish_size INTEGER NOT NULL DEFAULT 0,place TEXT,caught_at REAL NOT NULL,PRIMARY KEY(userid,guid))`); err != nil {
			return err
		}
	}
	for _, c := range []struct{ table, name, definition string }{
		{"rod_rigs", "extra", "TEXT NOT NULL DEFAULT '{}'"},
		{"accounts", "gold", "INTEGER NOT NULL DEFAULT 0"},
		{"accounts", "starter_bait", "TEXT NOT NULL DEFAULT 'worm_01'"},
		{"accounts", "password_hash", "TEXT"}, {"accounts", "login_name", "TEXT"},
		{"accounts", "logintoken", "TEXT"}, {"accounts", "logintoken_expires", "INTEGER"},
		{"accounts", "new_year_gift", "INTEGER NOT NULL DEFAULT 0"}, {"inventory", "count", "INTEGER NOT NULL DEFAULT 1"}, {"inventory", "used_at", "INTEGER NOT NULL DEFAULT 0"},
		{"inventory", "rig_split_source", "BLOB"},
		{"catch_pending", "rarity", "INTEGER"}, {"corf", "rarity", "INTEGER"}, {"corf", "bait", "TEXT"}, {"corf", "namedfish_id", "TEXT"}, {"catch_pending", "bait", "TEXT"}, {"catch_pending", "namedfish_id", "TEXT"},
	} {
		var present int
		if err = tx.QueryRow("SELECT count(*) FROM pragma_table_info(?) WHERE name=?", c.table, c.name).Scan(&present); err != nil {
			return err
		}
		if present != 0 {
			continue
		}
		if _, err = tx.Exec("ALTER TABLE " + c.table + " ADD COLUMN " + c.name + " " + c.definition); err != nil {
			return err
		}
		if c.name == "login_name" {
			if _, err = tx.Exec("UPDATE accounts SET login_name=name"); err != nil {
				return err
			}
		}
	}
	if _, err = tx.Exec("CREATE UNIQUE INDEX IF NOT EXISTS accounts_login_name ON accounts(login_name)"); err != nil {
		return err
	}
	return tx.Commit()
}

var errLoginExists = errors.New("name_exists")
var errNickExists = errors.New("nickname_exists")

func (a *accounts) register(login, nickname, hash string) (int64, error) {
	tx, err := a.db.Begin()
	if err != nil {
		return 0, err
	}
	defer tx.Rollback()
	var id int64
	var hasLogin, hasNickname bool
	err = tx.QueryRow("SELECT EXISTS(SELECT 1 FROM accounts WHERE login_name=?),EXISTS(SELECT 1 FROM accounts WHERE name=?)", login, nickname).Scan(&hasLogin, &hasNickname)
	if err != nil {
		return 0, err
	}
	if hasLogin {
		return 0, errLoginExists
	}
	if hasNickname {
		return 0, errNickExists
	}
	now := time.Now().Unix()
	err = tx.QueryRow(`INSERT INTO accounts(userid,name,login_name,password_hash,created_at,starter_bait,new_year_gift,level,exp,money,gold)
        SELECT coalesce(max(userid),1000000)+1,?,?,?,?,'bloodworm',1,1,0,5000,0 FROM accounts RETURNING userid`, nickname, login, strings.ToLower(hash), now).Scan(&id)
	if err != nil {
		return 0, err
	}
	for cat := 1; cat <= 11; cat++ {
		// 2026-11-17: new accounts start at level 1 with every skill category at 0%.
		if _, err = tx.Exec("INSERT INTO skill_state(userid,category,progress) VALUES(?,?,0)", id, cat); err != nil {
			return 0, err
		}
	}
	for _, gift := range a.gifts {
		guid := make([]byte, 16)
		rand.Read(guid)
		guid[6] = guid[6]&15 | 64
		guid[8] = guid[8]&63 | 128
		if _, err = tx.Exec("INSERT INTO inventory(userid,guid,item_id,price,count,bought_at) VALUES(?,?,?,0,1,?)", id, guid, gift, now); err != nil {
			return 0, err
		}
	}
	return id, tx.Commit()
}

type loginResult struct {
	ID        int64
	LongToken string
	Expires   int64
}

func (a *accounts) login(login, pass, token string, byToken bool) (loginResult, error) {
	var result loginResult
	tx, err := a.db.Begin()
	if err != nil {
		return result, err
	}
	defer tx.Rollback()
	query := `SELECT a.userid,coalesce(password_hash,''),coalesce(logintoken,''),coalesce(logintoken_expires,0)
        FROM accounts a LEFT JOIN admin_restrictions r ON r.userid=a.userid
        WHERE (coalesce(r.banned_until,0)<>-1 AND coalesce(r.banned_until,0)<=?) AND `
	now := time.Now().Unix()
	params := []any{now}
	if byToken {
		if token == "" {
			return result, sql.ErrNoRows
		}
		query += "logintoken=? AND (logintoken_expires IS NULL OR logintoken_expires>?)"
		params = append(params, token, now)
	} else {
		query += "login_name=?"
		params = append(params, login)
	}
	var stored string
	err = tx.QueryRow(query, params...).Scan(&result.ID, &stored, &result.LongToken, &result.Expires)
	if err != nil {
		return result, err
	}
	if !byToken && (stored == "" || subtle.ConstantTimeCompare([]byte(strings.ToLower(stored)), []byte(strings.ToLower(pass))) != 1) {
		return result, sql.ErrNoRows
	}
	if result.LongToken == "" || result.Expires <= now {
		result.LongToken = hex.EncodeToString(randomBytes(24))
		result.Expires = now + 30*86400
	}
	if _, err = tx.Exec("UPDATE accounts SET last_login=?,logintoken=?,logintoken_expires=? WHERE userid=?", now, result.LongToken, result.Expires, result.ID); err != nil {
		return result, err
	}
	if err = claimMissingGifts(tx, result.ID, now); err != nil {
		return result, err
	}
	return result, tx.Commit()
}

func claimMissingGifts(tx *sql.Tx, user, now int64) error {
	result, err := tx.Exec("UPDATE accounts SET new_year_gift=1 WHERE userid=? AND new_year_gift=0", user)
	if err != nil {
		return err
	}
	n, err := result.RowsAffected()
	if n == 0 || err != nil {
		return err
	}
	for _, id := range newYearGifts {
		_, err = tx.Exec(`INSERT INTO inventory(userid,guid,item_id,price,count,bought_at)
        SELECT ?,randomblob(16),?,0,1,? WHERE NOT EXISTS (SELECT 1 FROM inventory WHERE userid=? AND item_id=?)`, user, id, now, user, id)
		if err != nil {
			return err
		}
	}
	return nil
}

// randomBytes is a var so parity tests can replay the reference GUIDs.
var randomBytes = func(n int) []byte { b := make([]byte, n); rand.Read(b); return b }

func (a *accounts) allowed(id int64) bool {
	var ok bool
	err := a.db.QueryRow(`SELECT EXISTS(SELECT 1 FROM accounts a LEFT JOIN admin_restrictions r ON r.userid=a.userid WHERE a.userid=? AND coalesce(r.banned_until,0)<>-1 AND coalesce(r.banned_until,0)<=?)`, id, time.Now().Unix()).Scan(&ok)
	return err == nil && ok
}

// Authenticate the complete credential on reconnect without retaining a table of issued tokens.
type issuer struct{ key []byte }

func (i issuer) issue(id int64) string {
	suffix := strconv.FormatInt(time.Now().Unix()+1800, 10) + "|" + strconv.FormatInt(id, 10) + "|" + base64.RawURLEncoding.EncodeToString(randomBytes(160))
	return i.signature(suffix) + "|" + suffix
}
