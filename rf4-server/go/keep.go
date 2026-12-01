package main

import (
	"database/sql"
	"errors"
	"math/big"
)

const fishColumns = "guid,system_id,weight_g,length_m,fish_size,rarity,coalesce(place,''),coalesce(bait,''),caught_at,coalesce(namedfish_id,'')"

func (f *keepnetFish) scan(row interface{ Scan(...any) error }) error {
	return row.Scan(&f.guid, &f.species, &f.weight, &f.length, &f.size, &f.rarity, &f.place, &f.bait, &f.caught, &f.resident)
}

func (f *keepnetFish) normalize(e *economy, place string) {
	row, known := e.fishPrice(place, f.species)
	if !f.rarity.Valid && known {
		f.rarity = sql.NullInt64{Int64: row.rarityCode(), Valid: true}
	}
	tariff, local := e.Places[place][f.species]
	if f.size != 0 || (!known && !local) {
		return
	}
	f.size = 1
	kg := big.NewRat(int64(f.weight), 1000)
	for _, tier := range []struct {
		name      string
		threshold *decimal
		grade     int
	}{
		{"super_kg", row.Super, 4}, {"trophy_kg", row.Trophy, 3}, {"valuable_kg", row.Valuable, 2},
	} {
		threshold := tier.threshold
		if v, ok := tariff.Thresholds[tier.name]; ok {
			threshold = v
		}
		if threshold != nil && threshold.Sign() > 0 && kg.Cmp(threshold.Rat) >= 0 {
			f.size = tier.grade
			break
		}
	}
}

func (s *service) keepFish(user int64, args []byte) ([]byte, error) {
	empty := append(object(800), 0, 0, 0)
	// Some clients send an optional null argument after the two typed GUIDs.
	if len(args) != 37 && len(args) != 38 {
		return empty, nil
	}
	if args[1] != 0 || args[2] != 12 || args[19] != 12 || args[len(args)-1] > 1 {
		return empty, nil
	}
	if !(len(args) == 37 && args[0] == 2 || len(args) == 38 && args[0] == 3 && args[36] == 0) {
		return empty, nil
	}
	guid := args[20:36]
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	var f keepnetFish
	err = f.scan(tx.QueryRow("SELECT "+fishColumns+" FROM corf WHERE userid=? AND guid=?", user, guid))
	pending := err == sql.ErrNoRows
	if pending {
		err = f.scan(tx.QueryRow("SELECT "+fishColumns+` FROM catch_pending AS p WHERE p.userid=? AND p.guid=? AND NOT EXISTS
            (SELECT 1 FROM catch_dispositions AS d WHERE d.userid=p.userid AND d.guid=p.guid)`, user, guid))
		if err == sql.ErrNoRows {
			return empty, nil
		}
	}
	if err != nil {
		return nil, err
	}
	rules, err := s.catalog.market.load()
	if err != nil {
		return nil, err
	}
	if pending {
		place := f.place
		if place == "" {
			if err = tx.QueryRow("SELECT coalesce((SELECT place FROM last_place WHERE userid=?),'')", user).Scan(&place); err != nil {
				return nil, err
			}
		}
		f.normalize(rules, place)
		claimed, err := s.catalog.market.claimResident(tx, user, catchRow{id: f.species, place: f.place, resident: f.resident, bait: f.bait, grams: int64(f.weight), length: f.length, caught: f.caught, pending: true})
		if err != nil {
			return nil, err
		}
		if !claimed {
			return nil, errors.New("该明星居民已被其他玩家入护或卖出，请选择放生。")
		}
		_, err = tx.Exec(`INSERT INTO corf(userid,guid,system_id,weight_g,length_m,fish_size,rarity,place,bait,caught_at,namedfish_id)
            SELECT userid,guid,system_id,weight_g,length_m,?,?,place,bait,caught_at,namedfish_id FROM catch_pending WHERE userid=? AND guid=?`, f.size, f.rarity, user, guid)
		if err != nil {
			return nil, err
		}
		if _, err = tx.Exec("INSERT INTO catch_dispositions(userid,guid,action,namedfish_id) VALUES(?,?,'keep',nullif(?,''))", user, guid, f.resident); err != nil {
			return nil, err
		}
	}
	element, err := f.element(rules, fishRevision(), keepDefaults)
	if err != nil {
		return nil, err
	}
	if _, err = tx.Exec("DELETE FROM catch_pending WHERE userid=? AND guid=?", user, guid); err != nil {
		return nil, err
	}
	if err = tx.Commit(); err != nil {
		return nil, err
	}
	b := append(object(800), 3, 2, '6', '1', 1, 0)
	b = append(b, element...)
	return append(b, 0, 0), nil
}
