package main

import (
	"bytes"
	"crypto/sha256"
	"fmt"
	"testing"
	"time"
)

func shopArgs(shop, id string, price int64) []byte {
	b := append([]byte{1, 0, 20, byte(len(shop))}, shop...)
	if id != "" {
		b[0] = 3
		b = append(b, 20, byte(len(id)))
		b = append(b, id...)
		b = le.AppendUint64(append(b, 17), uint64(price))
	}
	return b
}

func TestMainlineShopShelvesAndLivebait(t *testing.T) {
	s := testService(t)
	user, err := s.accounts.register("shop", "Shopper", "hash")
	if err != nil {
		t.Fatal(err)
	}
	db := s.accounts.db
	if _, err = db.Exec("UPDATE accounts SET gold=100000 WHERE userid=?", user); err != nil {
		t.Fatal(err)
	}
	now := time.Unix(1800000000, 0)
	hashes := map[string]string{
		"fishingstore_012": "359049bce3d962cda783615e71707bed8d70473053e274442a74eca56bbac45b",
		"fishingstore_001": "359049bce3d962cda783615e71707bed8d70473053e274442a74eca56bbac45b",
		"farmstore_008":    "79909d19319173007d57a4041e2566940d0a91da11db39f9c11807ff241c4974",
		"foodstore_volhov": "32453a4b8414b532700f0636f7c473cea4e9e5658073dd2c556a3ab03ec9dde6",
	}
	for _, id := range []string{"reellineguide_1", "reelbrakeknob_1", "reelhandle_1", "reelstardrag_1", "reelgearled_1", "reelgearwormshaft_1"} {
		cfg, err := shopMetadata()
		if err != nil || cfg.allowed(cfg.config("fishingstore_012"), id) {
			t.Fatal("workshop part in retail catalog", id, err)
		}
	}
	for shop, h := range hashes {
		b, p, err := s.shopCall(user, 1, shopArgs(shop, "", 0), now)
		if err != nil || len(p) != 0 || fmt.Sprintf("%x", sha256.Sum256(b)) != h {
			t.Fatal(shop, len(b), err, fmt.Sprintf("%x", sha256.Sum256(b)))
		}
	}
	gold := int64(100000)
	for _, fish := range []string{"bluegill_lf", "gizshad_lf", "redsunfish_lf"} {
		for _, pack := range [][2]int64{{1, 6}, {10, 59}, {20, 118}, {50, 285}} {
			n, price := pack[0], pack[1]
			id := fish
			if n > 1 {
				id = fmt.Sprintf("box_%s_%d", fish, n)
			}
			for _, bad := range []struct {
				sub   byte
				price int64
			}{{2, price}, {3, 30000}} {
				b, p, e := s.shopCall(user, bad.sub, shopArgs("fishingstore_012", id, bad.price), now)
				if e != nil || len(p) != 0 || !bytes.Equal(b, declinedPurchase) {
					t.Fatal("decline", id, e)
				}
			}
			b, p, e := s.shopCall(user, 3, shopArgs("fishingstore_001", id, price), now)
			if e != nil || !bytes.HasPrefix(b, object(804)) || len(p) != 2 || p[0].main != 2 || p[1].main != 4 || int64(le.Uint16(p[1].payload[4:])) != n {
				t.Fatal("receipt", id, e, len(p))
			}
			gold -= price
		}
		var unique, units int
		if e := db.QueryRow("SELECT count(DISTINCT guid),sum(count) FROM inventory WHERE userid=? AND item_id=?", user, fish).Scan(&unique, &units); e != nil || unique != 81 || units != 81 {
			t.Fatal(fish, unique, units, e)
		}
	}
	var balance int64
	if e := db.QueryRow("SELECT gold FROM accounts WHERE userid=?", user).Scan(&balance); e != nil || balance != gold {
		t.Fatal(balance, e)
	}
	b, _, err := s.shopCall(user, 1, shopArgs("fishingstore_012", "", 0), now.Add(10*time.Minute))
	if err != nil || fmt.Sprintf("%x", sha256.Sum256(b)) != hashes["fishingstore_012"] {
		t.Fatal("restock", err)
	}
	if _, err = db.Exec("CREATE TRIGGER fail_inventory BEFORE INSERT ON inventory BEGIN SELECT RAISE(ABORT,'failed delivery');END"); err != nil {
		t.Fatal(err)
	}
	_, p, e := s.shopCall(user, 3, shopArgs("fishingstore_012", "bluegill_lf", 6), now)
	if e == nil || len(p) != 0 {
		t.Fatal("failed transaction acknowledged")
	}
	var sold int
	if e = db.QueryRow("SELECT sold FROM shop_stock WHERE shelf='fishingstore_012' AND item='bluegill_lf'").Scan(&sold); e != nil || sold != 1 {
		t.Fatal("stock rollback", sold, e)
	}
	if e = db.QueryRow("SELECT gold FROM accounts WHERE userid=?", user).Scan(&balance); e != nil || balance != gold {
		t.Fatal("payment rollback", balance, e)
	}
}
