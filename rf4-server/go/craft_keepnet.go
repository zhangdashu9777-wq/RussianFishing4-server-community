package main

import (
	"bytes"
	"database/sql"
	"encoding/hex"
	"errors"
	"math"
	"path/filepath"
	"strconv"
	"strings"
)

// Crafting from the keepnet: cut bait, live bait and frogs (inventory.
// craft_from_keepnet), taxidermy (specimens.craft) and its 9/4 quote.

func removalPush(guids [][]byte) serverPush {
	ids := le.AppendUint16([]byte{3, 3, '5', '2', '4', 1, 0, 6}, uint16(len(guids)))
	for _, g := range guids {
		ids = append(ids, g...)
	}
	return serverPush{4, 21, append(ids, 1)}
}

type cutSpec struct {
	weight, length float64
	maxQty         int64
	byWeight       bool
}

// cutBaitSpec is inventory.cut_bait_spec from data/craft_yield_rules.json:
// a key ending in "_" matches the products with that prefix.
func (s *service) cutBaitSpec(product string) (*cutSpec, bool, error) {
	var rules struct {
		SkillScaling bool `json:"skill_scaling"`
		Items        map[string]struct {
			Weight   float64 `json:"weight_g"`
			Length   float64 `json:"length_mm"`
			MaxQty   int64   `json:"max_qty"`
			ByWeight *bool   `json:"yield_by_weight"`
		}
	}
	if err := readJSON(filepath.Dir(s.catalog.dir), "craft_yield_rules.json", &rules); err != nil {
		return nil, false, nil // a missing table means no cut products
	}
	for key, v := range rules.Items {
		if product == key || strings.HasSuffix(key, "_") && strings.HasPrefix(product, key) {
			byWeight := strings.HasSuffix(key, "_")
			if v.ByWeight != nil {
				byWeight = *v.ByWeight
			}
			return &cutSpec{v.Weight, v.Length, v.MaxQty, byWeight}, rules.SkillScaling, nil
		}
	}
	return nil, rules.SkillScaling, nil
}

// pyNumber is json.dumps of an SQLite number as Python reads it.
func pyNumber(v any) string {
	switch x := v.(type) {
	case int64:
		return strconv.FormatInt(x, 10)
	case float64:
		return pyJSON(pyFloat(x))
	}
	return "null"
}

func numberOf(v any) float64 {
	switch x := v.(type) {
	case int64:
		return float64(x)
	case float64:
		return x
	}
	return math.NaN()
}

// craftFromKeepnet consumes the fish and stacks its bait, which keeps the
// fish's size unless it is a fixed cut. Pieces cut by weight ignore skill.
func (s *service) craftFromKeepnet(tx *sql.Tx, user int64, stock rigStock, source craftPick, rec craftRecipe, qty int64, progress float64, points, now int64) (craftMade, bool, error) {
	var made craftMade
	var species string
	var weight any
	var length float64
	err := tx.QueryRow("SELECT system_id,weight_g,length_m FROM corf WHERE userid=? AND guid=?", user, source.guid).Scan(&species, &weight, &length)
	found := err == nil
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return made, false, err
	}
	spec, scaling, err := s.cutBaitSpec(rec.Product)
	if err != nil {
		return made, false, err
	}
	if found && spec != nil && spec.weight > 0 && spec.byWeight {
		n := max(1, int64(math.Floor(max(0, numberOf(weight))/spec.weight)))
		if scaling {
			ref := float64(max(1, craftOutput(100, baitCategory, 0)))
			n = max(1, int64(math.RoundToEven(float64(n)*float64(craftOutput(progress, rec.Skill, points))/ref)))
		}
		if spec.maxQty > 0 {
			n = min(n, spec.maxQty)
		}
		qty = n
	} else {
		limit := int64(baitLiveMaxBatch)
		if rec.Product == "baitfrog" {
			limit = craftMaxBatch
		}
		qty = max(1, min(qty, limit))
	}
	if !found || species != source.item || !(length > 0 && !math.IsInf(length, 0)) || !(numberOf(weight) > 0) {
		return made, false, nil
	}
	var pieceLength, pieceWeight string
	switch {
	case spec != nil && spec.weight > 0 && spec.length > 0:
		pieceLength, pieceWeight = pyJSON(pyFloat(spec.length)), pyJSON(pyFloat(spec.weight))
	case rec.Product == "baitfrog":
		pieceLength, pieceWeight = "90.0", "50.0"
	default:
		pieceLength, pieceWeight = pyJSON(pyFloat(length*1000)), pyNumber(weight)
	}
	parts := `{"baitfish_length_mm": ` + pieceLength + `, "baitfish_weight_g": ` + pieceWeight + "}"
	g, total, err := craftStack(tx, user, stock, rec.Product, qty, parts, now)
	if err != nil {
		return made, false, err
	}
	if _, err = tx.Exec("DELETE FROM corf WHERE userid=? AND guid=?", user, source.guid); err != nil {
		return made, false, err
	}
	return craftMade{g, qty, total}, true, nil
}

// specimenInputs is handlers._specimen_inputs: one keepnet fish and at most
// one taxidermy coupon, no tools.
func specimenInputs(req *craftRequest) (*craftPick, []byte, bool) {
	var fish, coupons []craftPick
	for _, m := range req.materials {
		switch m.slot {
		case "bait_fishForCut":
			fish = append(fish, m)
		case "mat_coupon_chuchelo":
			coupons = append(coupons, m)
		}
	}
	if len(req.tools) > 0 || len(fish) != 1 || len(coupons) > 1 || len(req.materials) != len(fish)+len(coupons) ||
		len(coupons) == 1 && coupons[0].item != "coupon_chuchelo" {
		return nil, nil, false
	}
	if len(coupons) == 1 {
		return &fish[0], coupons[0].guid, true
	}
	return &fish[0], nil, true
}

// corfColumns is the keepnet row in the reference's column order.
var corfColumns = []string{"userid", "guid", "system_id", "weight_g", "length_m", "fish_size", "place", "caught_at", "bait", "rarity", "namedfish_id"}

// specimenQuote is specimens.quote: the price, waived by a usable coupon,
// with the fish row as the specimen records it.
func specimenQuote(tx *sql.Tx, user int64, rec craftRecipe, fish *craftPick, coupon []byte) (specimenPrice, string, bool, error) {
	price := specimenPrices[*rec.S58]
	values := make([]any, len(corfColumns))
	ptrs := make([]any, len(values))
	for k := range values {
		ptrs[k] = &values[k]
	}
	err := tx.QueryRow("SELECT "+strings.Join(corfColumns, ",")+" FROM corf WHERE userid=? AND guid=? AND system_id=?", user, fish.guid, fish.item).Scan(ptrs...)
	if errors.Is(err, sql.ErrNoRows) {
		return price, "", false, nil
	}
	if err != nil {
		return price, "", false, err
	}
	weight, length := numberOf(values[3]), numberOf(values[4])
	if !(weight > 0) || math.IsInf(length, 0) || !(length > 0) {
		return price, "", false, nil
	}
	if coupon != nil {
		var count int64
		err = tx.QueryRow("SELECT count FROM inventory WHERE userid=? AND guid=? AND item_id='coupon_chuchelo'", user, coupon).Scan(&count)
		if errors.Is(err, sql.ErrNoRows) {
			return price, "", false, nil
		}
		if err != nil {
			return price, "", false, err
		}
		stock, err := loadRigStock(tx, user)
		if err != nil {
			return price, "", false, err
		}
		if r, err := stock.rental(string(coupon)); count <= 0 || errors.Is(err, errRevokedRental) || err == nil && r.grant != "" {
			return price, "", false, nil
		} else if err != nil {
			return price, "", false, err
		}
		price.price = 0
	}
	fields := make([]string, len(corfColumns))
	for k, v := range values {
		var text string
		switch x := v.(type) {
		case []byte:
			if corfColumns[k] == "guid" {
				text = pyJSON(hex.EncodeToString(x))
			} else {
				text = pyJSON(string(x))
			}
		case string:
			text = pyJSON(x)
		default:
			text = pyNumber(x)
		}
		fields[k] = pyJSON(corfColumns[k]) + ": " + text
	}
	return price, "{" + strings.Join(fields, ", ") + "}", true, nil
}

// craftSpecimen mounts a keepnet fish: the plaque is paid in silver or
// gold (or with a coupon) and the fish leaves the keepnet.
func (s *service) craftSpecimen(tx *sql.Tx, user int64, req *craftRequest, rec craftRecipe, now int64) ([]byte, []serverPush, error) {
	fish, coupon, ok := specimenInputs(req)
	if !ok {
		return s.craftFail(tx, user)
	}
	price, saved, ok, err := specimenQuote(tx, user, rec, fish, coupon)
	if err != nil || !ok {
		if err != nil {
			return nil, nil, err
		}
		return s.craftFail(tx, user)
	}
	var balance int64
	if err = tx.QueryRow("SELECT "+price.currency+" FROM accounts WHERE userid=?", user).Scan(&balance); err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			return s.craftFail(tx, user)
		}
		return nil, nil, err
	}
	if balance < price.price {
		return s.craftFail(tx, user)
	}
	if s.catalog.backpack.Factory[rec.Product] == nil {
		return nil, nil, errors.New("标本没有可用模板。")
	}
	parts := `{"specimen_fish": ` + saved + `, "specimen_name": ` + pyJSON(req.customName) + "}"
	g, err := insertProduct(tx, user, rec.Product, 1, parts, now)
	if err != nil {
		return nil, nil, err
	}
	spent := [][]byte{fish.guid}
	var materials [][]byte
	if coupon != nil {
		var left int64
		if err = tx.QueryRow("UPDATE inventory SET count=count-1 WHERE userid=? AND guid=? RETURNING count", user, coupon).Scan(&left); err != nil {
			return nil, nil, err
		}
		if left <= 0 {
			stock, err := loadRigStock(tx, user)
			if err != nil {
				return nil, nil, err
			}
			if _, err = tx.Exec("DELETE FROM inventory WHERE userid=? AND guid=?", user, coupon); err != nil {
				return nil, nil, err
			}
			for _, t := range stock.meta {
				if _, err = tx.Exec("DELETE FROM "+t+" WHERE userid=? AND guid=?", user, coupon); err != nil {
					return nil, nil, err
				}
			}
			spent = append(spent, coupon)
		} else if materials, err = s.parentedElements(tx, user, []string{string(coupon)}); err != nil {
			return nil, nil, err
		}
	}
	d := digDrop{rec.Product, g, 1, 1}
	el, err := s.dropElement(tx, user, d, 1)
	if err != nil {
		return nil, nil, err
	}
	reply := craftResult(true, [][]byte{el}, [][]byte{bytes.Clone(el)}, nil, materials, spent)
	if _, err = tx.Exec("UPDATE accounts SET "+price.currency+"="+price.currency+"-? WHERE userid=?", price.price, user); err != nil {
		return nil, nil, err
	}
	if _, err = tx.Exec("DELETE FROM corf WHERE userid=? AND guid=?", user, fish.guid); err != nil {
		return nil, nil, err
	}
	var money, gold int64
	if err = tx.QueryRow("SELECT money,gold FROM accounts WHERE userid=?", user).Scan(&money, &gold); err != nil {
		return nil, nil, err
	}
	pushes := []serverPush{removalPush([][]byte{fish.guid}), walletPush(money, gold)}
	return reply, pushes, tx.Commit()
}

// craftQuote answers 9/4 with DTO501: the taxidermy price for this fish.
func (s *service) craftQuote(user int64, args []byte) ([]byte, error) {
	recipes, err := s.craftRecipes()
	if err != nil {
		return nil, err
	}
	req := parseCraftRequest(args)
	var rec craftRecipe
	ok := false
	if req != nil {
		rec, ok = recipes[req.recipe]
	}
	if !ok || rec.S58 == nil || specimenPrices[*rec.S58].currency == "" {
		return nil, errors.New("此制作配方没有可用报价。")
	}
	fish, coupon, ok := specimenInputs(req)
	if !ok {
		return nil, errors.New("请选择有效的鱼护材料。")
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	price, _, ok, err := specimenQuote(tx, user, rec, fish, coupon)
	if err != nil {
		return nil, err
	}
	if !ok {
		return nil, errors.New("标本材料或优惠券无效，请重新选择。")
	}
	if len(req.recipe) > 254 {
		return nil, errors.New("配方名称过长。")
	}
	var money, gold int64
	if price.currency == "gold" {
		gold = price.price
	} else {
		money = price.price
	}
	b := append(object(501), byte(len(req.recipe)))
	b = append(b, req.recipe...)
	b = le.AppendUint64(b, uint64(money))
	b = le.AppendUint64(b, uint64(gold))
	return le.AppendUint32(b, 1), nil
}
