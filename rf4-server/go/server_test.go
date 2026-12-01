package main

import (
	"database/sql"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

func testService(t *testing.T) *service {
	t.Helper()
	db, err := openAccounts(filepath.Join(t.TempDir(), "accounts.db"), "../data/item_defs.json")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.db.Close() })
	catalog, err := loadCatalog("../data")
	if err != nil {
		t.Fatal(err)
	}
	return &service{accounts: db, tokens: issuer{randomBytes(64)}, host: "127.0.0.1", port: 9341, registration: true, catalog: catalog}
}

func TestLegacyAccountAndConcurrentRegistration(t *testing.T) {
	path := filepath.Join(t.TempDir(), "legacy.db")
	raw, err := sql.Open("sqlite", path)
	if err != nil {
		t.Fatal(err)
	}
	_, err = raw.Exec(`CREATE TABLE accounts(id INTEGER PRIMARY KEY,userid INTEGER UNIQUE,name TEXT UNIQUE,
        level INTEGER,exp INTEGER,money INTEGER,created_at INTEGER,last_login INTEGER,steam_id TEXT);
        INSERT INTO accounts(id,userid,name,level,exp,money) VALUES(1,17,'Old',32,100,999)`)
	raw.Close()
	if err != nil {
		t.Fatal(err)
	}
	db, err := openAccounts(path, "../data/item_defs.json")
	if err != nil {
		t.Fatal(err)
	}
	n := 0
	var m sync.Mutex
	var wg sync.WaitGroup
	for i := 0; i < 10; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, err := db.register("new", "New", strings.Repeat("a", 40))
			if err == nil {
				m.Lock()
				n++
				m.Unlock()
			} else if err != errLoginExists {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	if n != 1 {
		t.Fatalf("%d successful registrations", n)
	}
	db.db.Close()
	db, err = openAccounts(path, "../data/item_defs.json")
	if err != nil {
		t.Fatal(err)
	}
	defer db.db.Close()
	var level, money int
	if err = db.db.QueryRow("SELECT level,money FROM accounts WHERE userid=17 AND login_name='Old' AND starter_bait='worm_01'").Scan(&level, &money); err != nil || level != 32 || money != 999 {
		t.Fatal("legacy account changed", err)
	}
	if _, err = db.login("new", strings.Repeat("a", 40), "", false); err != nil {
		t.Fatal(err)
	}
}
