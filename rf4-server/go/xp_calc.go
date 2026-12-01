package main

import (
	"bytes"
	"cmp"
	"encoding/json"
	"errors"
	"math/big"
	"os"
	"path/filepath"
)

// fish_prices.json rows with their JSON number text, in file order. The XP
// breakdown prints these values as Python Decimals.
type xpPriceRow map[string]json.RawMessage

type xpPrices struct {
	order []string
	rows  map[string]map[string]xpPriceRow
}

func readXPPrices(dir string) (*xpPrices, error) {
	raw, err := os.ReadFile(filepath.Join(dir, "fish_prices.json"))
	if err != nil {
		return nil, err
	}
	var doc struct{ Places json.RawMessage }
	if err = json.Unmarshal(raw, &doc); err != nil {
		return nil, err
	}
	places, err := orderedRaw(doc.Places)
	if err != nil {
		return nil, err
	}
	p := &xpPrices{rows: map[string]map[string]xpPriceRow{}}
	for _, e := range places {
		var rows map[string]xpPriceRow
		if err = json.Unmarshal(e.raw, &rows); err != nil {
			return nil, err
		}
		p.order = append(p.order, e.key)
		p.rows[e.key] = rows
	}
	return p, nil
}

// lookup is market.lookup_with_source: the map, else the first map with the fish.
func (p *xpPrices) lookup(place, species string) (xpPriceRow, string) {
	if row, ok := p.rows[place][species]; ok && place != "" {
		return row, place
	}
	for _, name := range p.order {
		if row, ok := p.rows[name][species]; ok {
			return row, name
		}
	}
	return nil, ""
}

func (r xpPriceRow) dec(key string) (pyDec, bool) {
	raw := bytes.TrimSpace(r[key])
	if len(raw) == 0 || string(raw) == "null" {
		return pyDec{}, false
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return pyDecString(s)
	}
	return pyDecJSON(json.Number(raw))
}

func (r xpPriceRow) text(key string) any {
	var s *string
	if json.Unmarshal(r[key], &s) != nil || s == nil {
		return nil
	}
	return *s
}

var quoteTiers = []string{"valuable_kg", "large_kg", "trophy_kg", "super_kg"}

// quoteFresh is market.quote_fish without the market snapshot or a catch
// time: the effective thresholds and the fresh sale price in cents.
func (e *economy) quoteFresh(place, species string, row xpPriceRow, grams int64) (int64, map[string]*big.Rat, error) {
	tariff := e.Places[place][species]
	thresholds := map[string]*big.Rat{}
	for _, k := range quoteTiers {
		if d, ok := row.dec(k); ok {
			thresholds[k] = d.rat()
		}
		if v, ok := tariff.Thresholds[k]; ok {
			thresholds[k] = nil
			if v != nil {
				thresholds[k] = v.Rat
			}
		}
	}
	var previous *big.Rat
	for _, k := range quoteTiers {
		if t := thresholds[k]; t != nil {
			if previous != nil && t.Cmp(previous) < 0 {
				return 0, nil, errors.New("fish thresholds must be ordered")
			}
			previous = t
		}
	}
	kg := big.NewRat(grams, 1000)
	tier := "under"
	for i, k := range quoteTiers {
		if t := thresholds[k]; t != nil && kg.Cmp(t) >= 0 {
			tier = tiers[i+1]
		}
	}
	rate := new(big.Rat)
	minimum := int64(0)
	if r := tariff.Rates[tier]; r != nil {
		rate.Set(r.Rat)
		minimum = tariff.Minimum
	} else {
		if d, ok := row.dec("price_per_kg"); ok {
			rate = d.rat()
		} else if raw, present := row["price_per_kg"]; present && string(raw) == "null" {
			return 0, nil, errors.New("missing price_per_kg")
		}
		rate.Mul(rate, e.Fallback.Multipliers[tier].Rat)
		minimum = e.Fallback.Minimum
	}
	amount := new(big.Rat).Mul(kg, rate)
	amount.Mul(amount, big.NewRat(100, 1))
	if amount.Cmp(new(big.Rat).SetInt64(1<<63-1)) > 0 {
		return 0, thresholds, nil
	}
	cents := roundHalfUp(amount).Int64()
	if amount.Sign() > 0 {
		cents = max(minimum, cents)
	}
	return cents, thresholds, nil
}

// theoreticalMax: the highest fresh sale of the species in any map within
// the row's maximum weight, probing the gram below every tier boundary.
func (e *economy) theoreticalMax(p *xpPrices, species string) (*int64, string, error) {
	var best *int64
	bestPlace := ""
	for _, place := range p.order {
		row, ok := p.rows[place][species]
		if !ok {
			continue
		}
		maxKg, ok := row.dec("max_kg")
		if !ok {
			continue
		}
		maxG := new(big.Int).Quo(maxKg.mul(pyDecInt(1000)).rat().Num(), maxKg.mul(pyDecInt(1000)).rat().Denom()).Int64()
		if maxG < 1 {
			continue
		}
		cents, thresholds, err := e.quoteFresh(place, species, row, maxG)
		if err != nil {
			return nil, "", err
		}
		candidates := []int64{cents}
		for _, k := range quoteTiers {
			t := thresholds[k]
			if t == nil {
				continue
			}
			g := new(big.Rat).Mul(t, big.NewRat(1000, 1))
			ceil := new(big.Int).Quo(g.Num(), g.Denom())
			if !g.IsInt() {
				ceil.Add(ceil, big.NewInt(1))
			}
			last := ceil.Int64() - 1
			if last >= 1 && last < maxG {
				c, _, err := e.quoteFresh(place, species, row, last)
				if err != nil {
					return nil, "", err
				}
				candidates = append(candidates, c)
			}
		}
		for _, c := range candidates {
			if best == nil || c > *best {
				v := c
				best, bestPlace = &v, place
			}
		}
	}
	return best, bestPlace, nil
}

type xpInput struct {
	species, place, rod, method string
	weightG                     int64
	premium, happy              bool
	drinkLimit                  int64
	drink                       *drinkStatus
}

// calculateXP is experience.calculate in price_weight mode.
func (r *xpRules) calculateXP(e *economy, p *xpPrices, in xpInput) (int64, map[string]any, error) {
	if in.species == "" || len(in.species) > 128 || in.weightG < 1 || in.weightG > 2147483647 {
		return 0, nil, errors.New("invalid catch for experience")
	}
	b := map[string]any{"grade": nil, "price_per_kg": nil, "price_basis_silver": "0", "rarity": nil,
		"xp_per_silver": nil, "reason": "unknown_species", "high_value_species": false,
		"theoretical_max_price_silver": nil, "theoretical_price_place": nil}
	row, source := p.lookup(in.place, in.species)
	var src any
	if source != "" {
		src = source
	}
	b["source_place"] = src
	b["location_fallback"] = source != "" && source != in.place
	base, coefficient := pyDecInt(0), pyDecInt(0)
	gradeMult := big.NewRat(1, 1)
	gradeMultFloat := 1.0
	if row != nil {
		b["rarity"] = row.text("rarity")
		perKg, ok := row.dec("price_per_kg")
		if !ok {
			b["reason"] = "missing_price"
		} else {
			kg := pyDivInt(in.weightG, 1000)
			grade := tierUnder
			var previous *big.Rat
			for i, key := range []string{"valuable_kg", "trophy_kg", "super_kg"} {
				t, ok := row.dec(key)
				if !ok {
					continue
				}
				if previous != nil && t.rat().Cmp(previous) < 0 {
					return 0, nil, errors.New("table weight thresholds must be ordered")
				}
				previous = t.rat()
				if kg.rat().Cmp(t.rat()) >= 0 {
					grade = tierValue + i
				}
			}
			rarity, _ := b["rarity"].(string)
			rate := r.Price.Ordinary
			for _, name := range r.Price.Rarities {
				if rarity == name {
					rate = r.Price.Rare
				}
			}
			rateDec, _ := pyDecJSON(rate)
			if r.Price.HighValue != nil && perKg.coef.Sign() > 0 {
				maxCents, maxPlace, err := e.theoreticalMax(p, in.species)
				if err != nil {
					return 0, nil, err
				}
				if maxCents != nil {
					price := pyDivInt(*maxCents, 100)
					qualifies := price.rat().Cmp(r.Price.HighValue.Threshold.Rat) > 0
					b["high_value_species"] = qualifies
					b["theoretical_max_price_silver"] = price.String()
					b["theoretical_price_place"] = maxPlace
					if qualifies {
						rateDec, _ = pyDecJSON(r.Price.HighValue.Rate)
					}
				}
			}
			if grade >= tierStar {
				gradeMult.Mul(gradeMult, r.Price.Trophy.Rat)
			}
			if grade == tierSuper {
				gradeMult.Mul(gradeMult, r.Price.Super.Rat)
			}
			gradeMultFloat, _ = gradeMult.Float64()
			basis := perKg.mul(kg)
			base, coefficient = basis.mul(rateDec), perKg.mul(rateDec)
			b["grade"] = grade
			b["price_per_kg"] = perKg.String()
			b["price_basis_silver"] = basis.String()
			b["xp_per_silver"] = rateDec.String()
			b["reason"] = "ok"
			if perKg.coef.Sign() == 0 {
				b["reason"] = "zero_price"
			}
		}
	}
	equipment := map[string]any{}
	equipMult := big.NewRat(1, 1)
	var ids []any
	if in.rod != "" {
		ids = append(ids, in.rod)
		if m, ok := r.Equipment[in.rod]; ok {
			f, _ := m.Float64()
			equipment[in.rod] = pyFloat(f)
			equipMult.Mul(equipMult, m.Rat)
		}
	}
	if ids == nil {
		ids = []any{}
	}
	premium, happy := big.NewRat(1, 1), big.NewRat(1, 1)
	if in.premium {
		premium = r.Premium.Rat
	}
	if in.happy {
		happy = r.Happy.Rat
	}
	catch := big.NewRat(1, 1)
	if r.Catch != nil {
		catch = r.Catch.Rat
	}
	drinkFactor := big.NewRat(1, 1)
	drinkFloat := 1.0
	if in.drink != nil {
		drinkFloat = in.drink.multiplier
		d, _ := pyDecString(pyRepr(drinkFloat))
		drinkFactor = d.rat()
	}
	amount := new(big.Rat).Mul(drinkFactor, base.rat())
	for _, m := range []*big.Rat{gradeMult, equipMult, premium, happy, catch} {
		amount.Mul(amount, m)
	}
	gain := roundHalfUp(amount).Int64()
	ratFloat := func(x *big.Rat) pyFloat { f, _ := x.Float64(); return pyFloat(f) }
	for k, v := range map[string]any{"xp": gain, "species": in.species, "weight_g": in.weightG, "mode": r.Mode,
		"base_xp": pyFloat(base.float()), "xp_per_kg": pyFloat(coefficient.float()),
		"grade_multiplier": pyFloat(gradeMultFloat), "weight_multiplier": pyFloat(1), "fishing_method": cmp.Or(in.method, "unknown"),
		"method_multiplier": pyFloat(1), "equipment": equipment, "equipment_ids": ids,
		"equipment_multiplier": ratFloat(equipMult), "premium_multiplier": ratFloat(premium),
		"drink_multiplier": pyFloat(drinkFloat), "happy_hour_multiplier": ratFloat(happy),
		"catch_xp_multiplier": ratFloat(catch), "formula_source": r.Formula} {
		b[k] = v
	}
	if in.place != "" {
		b["place"] = in.place
	} else {
		b["place"] = nil
	}
	if r.Formula == "" {
		b["formula_source"] = "local_estimate"
	}
	b["drink"] = map[string]any{"alcohol_percent": pyFloat(0), "items": []any{}, "limit": in.drinkLimit,
		"multiplier": pyFloat(1), "nonalcohol_percent": pyFloat(0), "percent": pyFloat(0), "portions": int64(0)}
	if in.drink != nil {
		b["drink"] = in.drink.detail
	}
	return gain, b, nil
}

// skills.rod_fishing_style: the skill family of a rod by its item prefix.
func rodFishingStyle(rod string) string {
	switch itemPrefix(rod) {
	case "tele", "bolo", "match", "pomor", "rouba", "surv":
		return "float"
	case "spin", "cast", "jerk":
		return "spin"
	case "feeder", "picker", "carp", "spod", "mark":
		return "bottom"
	case "pilkr", "boatr":
		return "sea"
	}
	return ""
}
