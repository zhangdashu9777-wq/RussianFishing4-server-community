package main

import (
	"bytes"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"
	"unicode/utf8"
)

// Personal-profile card storage (native container 18).
const cardContainer = 18

// cardNow is the card action clock; tests pin it.
var cardNow = func() int64 { return time.Now().Unix() }

var errCardAction = errors.New("卡牌状态或报价已变化，请刷新后重试；已入册的卡须先移出，才能出售。")

type cardDeckDef struct {
	Cards   []string `json:"cards"`
	Rewards []string `json:"reward_items"`
	Points  int      `json:"reward_points"`
}

var cardDecks struct {
	once   sync.Once
	err    error
	decks  map[string]cardDeckDef
	prices map[string]int64
}

func loadCardDecks(dir string) error {
	cardDecks.once.Do(func() {
		var doc struct{ Decks map[string]cardDeckDef }
		raw, err := os.ReadFile(filepath.Join(dir, "card_collection_defs.json"))
		if err == nil {
			err = json.Unmarshal(raw, &doc)
		}
		if err != nil {
			cardDecks.err = err
			return
		}
		cardDecks.decks = doc.Decks
		// cardprotocol.sale_price: silver cents at class 78 definition +0x60.
		cardDecks.prices = map[string]int64{}
		invalid := map[string]bool{}
		var full struct {
			Items []struct {
				S50    string
				IClass int
				Ext    []string
			}
		}
		if raw, err := os.ReadFile(filepath.Join(dir, "item_defs_full.json")); err == nil && json.Unmarshal(raw, &full) == nil {
			for _, it := range full.Items {
				if it.IClass != 78 || it.S50 == "" {
					continue
				}
				if len(it.Ext) == 0 || !strings.HasPrefix(it.Ext[0], "0x") || len(it.Ext[0]) > 18 {
					invalid[it.S50] = true
					continue
				}
				v, err := strconv.ParseUint(it.Ext[0][2:], 16, 64)
				if err != nil || v > math.MaxInt64 {
					invalid[it.S50] = true
					continue
				}
				if old, ok := cardDecks.prices[it.S50]; ok && old != int64(v) {
					invalid[it.S50] = true
				}
				cardDecks.prices[it.S50] = int64(v)
			}
		}
		for id := range invalid {
			delete(cardDecks.prices, id)
		}
	})
	return cardDecks.err
}

type deckRow struct {
	guid     []byte
	system   string
	created  int64
	sealedAt int64
}

func cardList(tx *sql.Tx, user int64, where string) ([]cardRow, error) {
	rows, err := tx.Query(cardInstanceQuery+where, user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []cardRow
	for rows.Next() {
		c, err := scanCard(rows.Scan)
		if err != nil {
			return nil, err
		}
		out = append(out, c)
	}
	return out, rows.Err()
}

func pendingCards(tx *sql.Tx, user int64) ([]cardRow, error) {
	return cardList(tx, user, " WHERE p.userid=? AND s.state='pending' ORDER BY p.acquired_at,p.guid")
}

func albumCards(tx *sql.Tx, user int64) ([]cardRow, error) {
	return cardList(tx, user, ` JOIN player_card_slots slot ON slot.userid=p.userid AND slot.card_guid=p.guid
        AND slot.deck_guid=s.deck_guid AND slot.item_id=p.item_id
        JOIN player_card_decks d ON d.userid=slot.userid AND d.guid=slot.deck_guid
        WHERE p.userid=? AND s.state='album' ORDER BY p.acquired_at,p.guid`)
}

func cardDeckRows(tx *sql.Tx, user int64) ([]deckRow, error) {
	rows, err := tx.Query(`SELECT d.guid,d.system_id,d.created_at,COALESCE(r.sealed_at,0) FROM player_card_decks d
        LEFT JOIN player_card_deck_claims r ON r.userid=d.userid AND r.deck_guid=d.guid WHERE d.userid=? ORDER BY d.created_at,d.guid`, user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []deckRow
	for rows.Next() {
		var d deckRow
		if err := rows.Scan(&d.guid, &d.system, &d.created, &d.sealedAt); err != nil {
			return nil, err
		}
		out = append(out, d)
	}
	return out, rows.Err()
}

// cardStorageGUIDs is cardcollection.storage_guids: loose cards, collected
// cards, then decks.
func cardStorageGUIDs(tx *sql.Tx, user int64) ([][]byte, error) {
	pending, err := pendingCards(tx, user)
	if err != nil {
		return nil, err
	}
	album, err := albumCards(tx, user)
	if err != nil {
		return nil, err
	}
	decks, err := cardDeckRows(tx, user)
	if err != nil {
		return nil, err
	}
	var out [][]byte
	for _, c := range append(pending, album...) {
		out = append(out, c.guid)
	}
	for _, d := range decks {
		out = append(out, d.guid)
	}
	return out, nil
}

// deckElement is a DTO11304 holding only the player's chosen cards.
func (s *service) deckElement(tx *sql.Tx, user int64, d deckRow) ([]byte, error) {
	album, err := albumCards(tx, user)
	if err != nil {
		return nil, err
	}
	def := cardTables.defs[d.system]
	if len(def) < 3 {
		return nil, errors.New("unknown card deck definition")
	}
	var members [][]byte
	for _, c := range album {
		if bytes.Equal(c.deck, d.guid) {
			el, err := s.cardElement(c, d.guid)
			if err != nil {
				return nil, err
			}
			members = append(members, el)
		}
	}
	out := le.AppendUint16(append(object(11304), 3, 3, '3', '6', '2'), uint16(len(members)))
	for _, m := range members {
		out = append(out, m...)
	}
	sealed := uint64(0)
	if d.sealedAt != 0 {
		sealed = catchFiletime(float64(d.sealedAt))
	}
	out = le.AppendUint64(out, sealed)
	out = append(append(out, d.guid...), 0, cardContainer)
	out = le.AppendUint32(out, uint32(def[0]))
	out = le.AppendUint32(out, math.Float32bits(1))
	out = le.AppendUint32(out, math.Float32bits(1))
	out = le.AppendUint64(out, fishRevision())
	out = le.AppendUint64(out, catchFiletime(float64(d.created)))
	out = le.AppendUint32(out, uint32(def[2])|0x800)
	return append(out, 0, 0, 0, 0, 0, 0, 0, 0), nil
}

// cardObjects is cardcollection.objects: owned decks and cards by GUID.
func (s *service) cardObjects(tx *sql.Tx, user int64, requested [][]byte) ([][]byte, error) {
	if err := cardTables.load(filepath.Dir(s.catalog.dir)); err != nil {
		return nil, err
	}
	decks, err := cardDeckRows(tx, user)
	if err != nil {
		return nil, err
	}
	var out [][]byte
	for _, g := range requested {
		found := false
		for _, d := range decks {
			if bytes.Equal(d.guid, g) {
				el, err := s.deckElement(tx, user, d)
				if err != nil {
					return nil, err
				}
				out, found = append(out, el), true
				break
			}
		}
		if found {
			continue
		}
		c, err := loadCard(tx, user, g)
		if err != nil {
			return nil, err
		}
		if c != nil {
			el, err := s.cardElement(*c, c.deck)
			if err != nil {
				return nil, err
			}
			out = append(out, el)
		}
	}
	return out, nil
}

func array61(objects [][]byte) []byte {
	out := le.AppendUint16([]byte{3, 2, '6', '1'}, uint16(len(objects)))
	for _, o := range objects {
		out = append(out, o...)
	}
	return out
}

// cardStorageRead answers 4/1, 4/4 and 4/5 for container 18.
func (s *service) cardStorageRead(tx *sql.Tx, user int64, sub byte, offset, limit uint32, requested []string) ([]byte, error) {
	guids, err := cardStorageGUIDs(tx, user)
	if err != nil {
		return nil, err
	}
	switch sub {
	case 1:
		out := le.AppendUint32(object(133), uint32(len(guids)))
		out = le.AppendUint32(out, math.MaxInt32)
		return le.AppendUint32(out, 0), nil
	case 4:
		if limit < 1 || limit > 500 {
			return nil, errors.New("容器请求参数无效。")
		}
		start, end := min(int(offset), len(guids)), min(int(offset)+int(limit), len(guids))
		out := le.AppendUint16([]byte{6}, uint16(end-start))
		for _, g := range guids[start:end] {
			out = append(out, g...)
		}
		return out, nil
	}
	var wanted [][]byte
	for _, g := range requested {
		wanted = append(wanted, []byte(g))
	}
	objects, err := s.cardObjects(tx, user, wanted)
	if err != nil {
		return nil, err
	}
	return array61(objects), nil
}

// cardUpdate is cardcollection.update: DTO800 (or DTO809 after sealing) with
// the changed cards and decks and the GUIDs that left storage.
func (s *service) cardUpdate(tx *sql.Tx, user int64, changed, removed [][]byte, sealed, rewarded bool) ([]byte, error) {
	objects, err := s.cardObjects(tx, user, changed)
	if err != nil {
		return nil, err
	}
	body := []byte{0}
	if len(objects) > 0 {
		body = array61(objects)
	}
	body = append(body, 0)
	if len(removed) > 0 {
		ids := le.AppendUint16([]byte{6}, uint16(len(removed)))
		for _, g := range removed {
			ids = append(ids, g...)
		}
		body = append(body, ids...)
	} else {
		body = append(body, 0)
	}
	if !sealed {
		return append(object(800), body...), nil
	}
	var prizes [][]byte
	if rewarded {
		for _, g := range changed {
			rows, err := tx.Query(`SELECT a.guid,a.item_id,a.awarded_at,a.flags,a.position FROM profile_awards a JOIN player_card_decks d
                ON a.userid=d.userid AND a.award_key='card_deck:'||d.system_id||':'||a.item_id
                WHERE d.userid=? AND d.guid=? AND a.source='card_deck'`, user, g)
			if err != nil {
				return nil, err
			}
			for rows.Next() {
				var guid []byte
				var item string
				var at sql.NullFloat64
				var flags, position int64
				if err := rows.Scan(&guid, &item, &at, &flags, &position); err != nil {
					rows.Close()
					return nil, err
				}
				prizes = append(prizes, awardElement(guid, item, at, flags, position))
			}
			rows.Close()
		}
	}
	reward := append(object(811), 4)
	points := uint32(0)
	if rewarded {
		points = 1
	}
	reward = le.AppendUint32(reward, points)
	if len(prizes) > 0 {
		reward = append(reward, array61(prizes)...)
	} else {
		reward = append(reward, 0)
	}
	reward = append(reward, 0)
	out := le.AppendUint16(append(object(809), 3, 3, '1', '7', '3'), 1)
	return append(append(out, reward...), body...), nil
}

// awardElement is profileawards.award_object (DTO2015), display-only.
func awardElement(guid []byte, item string, at sql.NullFloat64, flags, position int64) []byte {
	def := cardTables.defs[item]
	out := le.AppendUint32(object(2015), uint32(position))
	out = append(append(out, byte(flags)), guid...)
	out = append(out, 0, 0)
	if len(def) >= 3 {
		out = le.AppendUint32(out, uint32(def[0]))
	} else {
		out = le.AppendUint32(out, 0)
	}
	out = le.AppendUint32(out, math.Float32bits(1))
	out = le.AppendUint32(out, math.Float32bits(1))
	filetime := uint64(0)
	if at.Valid && at.Float64 != 0 {
		filetime = catchFiletime(at.Float64)
	}
	ticks := uint64(0)
	if filetime != 0 {
		ticks = filetime + 504911232000000000
	}
	out = le.AppendUint64(le.AppendUint64(out, ticks), filetime)
	if len(def) >= 3 {
		out = le.AppendUint32(out, uint32(def[2]))
	} else {
		out = le.AppendUint32(out, 0)
	}
	return append(out, 0, 0, 0, 0, 0, 0, 0, 0)
}

// cardArgs reads the native card RPC arguments (cardprotocol._Arguments).
type cardArgs struct {
	b   []byte
	pos int
	err bool
}

func newCardArgs(b []byte, count byte) *cardArgs {
	a := &cardArgs{b: b, pos: 2}
	a.err = len(b) < 2 || b[0] != count || b[1] != 0
	return a
}

func (a *cardArgs) take(n int) []byte {
	if a.err || a.pos+n > len(a.b) {
		a.err = true
		return make([]byte, n)
	}
	v := a.b[a.pos : a.pos+n]
	a.pos += n
	return v
}

func (a *cardArgs) guid(allowEmpty bool) []byte {
	if a.take(1)[0] != 0x0c {
		a.err = true
	}
	g := a.take(16)
	if !allowEmpty && bytes.Equal(g, make([]byte, 16)) {
		a.err = true
	}
	return g
}

func (a *cardArgs) finish() bool {
	rest := a.b[min(a.pos, len(a.b)):]
	return !a.err && (bytes.Equal(rest, []byte{0}) || bytes.Equal(rest, []byte{1}))
}

// cardAction handles 27/1 sell, 27/2 collect, 27/3 remove and 27/4 seal.
func (s *service) cardAction(user int64, sub byte, args []byte) ([]byte, error) {
	dir := filepath.Dir(s.catalog.dir)
	if err := loadCardDecks(dir); err != nil {
		return nil, err
	}
	if err := cardTables.load(dir); err != nil {
		return nil, err
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	now := cardNow()
	var reply []byte
	switch sub {
	case 1:
		reply, err = s.sellCards(tx, user, args, now)
	case 2:
		reply, err = s.collectCard(tx, user, args, now)
	case 3:
		reply, err = s.removeCard(tx, user, args, now)
	case 4:
		reply, err = s.sealDeck(tx, user, args, now)
	default:
		return nil, fmt.Errorf("Go 服务端尚未实现 27/%d。", sub)
	}
	if err != nil {
		return nil, err
	}
	return reply, tx.Commit()
}

func (s *service) sellCards(tx *sql.Tx, user int64, args []byte, now int64) ([]byte, error) {
	a := newCardArgs(args, 2)
	if a.take(1)[0] != 6 {
		return nil, errCardAction
	}
	n := int(le.Uint16(a.take(2)))
	var guids [][]byte
	seen := map[string]bool{}
	for range n {
		g := bytes.Clone(a.take(16))
		if bytes.Equal(g, make([]byte, 16)) || seen[string(g)] {
			return nil, errCardAction
		}
		seen[string(g)] = true
		guids = append(guids, g)
	}
	if a.take(1)[0] != 0x11 {
		return nil, errCardAction
	}
	quote := int64(le.Uint64(a.take(8)))
	if n == 0 || quote < 0 || !a.finish() {
		return nil, errCardAction
	}
	var money int64
	if err := tx.QueryRow("SELECT money FROM accounts WHERE userid=?", user).Scan(&money); err != nil {
		return nil, err
	}
	total, paid := int64(0), int64(0)
	type sale struct {
		guid  []byte
		item  string
		price int64
	}
	var fresh []sale
	for _, g := range guids {
		var price int64
		err := tx.QueryRow("SELECT amount_cents FROM player_card_sales WHERE userid=? AND guid=?", user, g).Scan(&price)
		if err == nil {
			total += price
			continue
		}
		if !errors.Is(err, sql.ErrNoRows) {
			return nil, err
		}
		c, err := loadCard(tx, user, g)
		if err != nil {
			return nil, err
		}
		if c == nil || c.state != "pending" {
			return nil, errCardAction
		}
		price, ok := cardDecks.prices[c.item]
		if !ok {
			return nil, errCardAction
		}
		fresh = append(fresh, sale{g, c.item, price})
		total += price
		paid += price
	}
	if total != quote || paid > math.MaxInt64-money {
		return nil, errCardAction
	}
	for _, e := range fresh {
		res, err := tx.Exec("UPDATE player_card_states SET state='sold',updated_at=?,reason='player_sale' WHERE userid=? AND guid=? AND state='pending'", now, user, e.guid)
		if err != nil {
			return nil, err
		}
		if n, _ := res.RowsAffected(); n != 1 {
			return nil, errCardAction
		}
		if _, err = tx.Exec("INSERT INTO player_card_sales(userid,guid,item_id,amount_cents,sold_at) VALUES(?,?,?,?,?)", user, e.guid, e.item, e.price, now); err != nil {
			return nil, err
		}
	}
	if paid > 0 {
		if _, err := tx.Exec("UPDATE accounts SET money=money+? WHERE userid=?", paid, user); err != nil {
			return nil, err
		}
	}
	return s.cardUpdate(tx, user, nil, guids, false, false)
}

func (s *service) collectCard(tx *sql.Tx, user int64, args []byte, now int64) ([]byte, error) {
	a := newCardArgs(args, 3)
	var deckID string
	switch a.take(1)[0] {
	case 0x14:
		n := int(a.take(1)[0])
		if n == 255 {
			return nil, errCardAction
		}
		deckID = string(a.take(n))
	case 0x15:
		n := int(le.Uint16(a.take(2)))
		if n == 65535 {
			return nil, errCardAction
		}
		deckID = string(a.take(n))
	default:
		return nil, errCardAction
	}
	if deckID == "" || deckID != strings.TrimSpace(deckID) || !utf8.ValidString(deckID) || strings.IndexFunc(deckID, unicode.IsControl) >= 0 {
		return nil, errCardAction
	}
	deckGUID := make([]byte, 16)
	if a.pos < len(a.b) && a.b[a.pos] == 0x17 {
		a.pos++
	} else {
		deckGUID = bytes.Clone(a.guid(true))
	}
	cardGUIDArg := bytes.Clone(a.guid(false))
	if !a.finish() {
		return nil, errCardAction
	}
	def, ok := cardDecks.decks[deckID]
	if !ok {
		return nil, errCardAction
	}
	card, err := loadCard(tx, user, cardGUIDArg)
	if err != nil {
		return nil, err
	}
	if card == nil || !contains(def.Cards, card.item) {
		return nil, errCardAction
	}
	legacy := uuid5URL(fmt.Sprintf("rf4:profile-card-deck:%d:%s:native", user, deckID))
	var alias []byte
	if bytes.Equal(deckGUID, legacy) {
		alias = deckGUID
	}
	var deck []byte
	var query string
	var qargs []any
	if !bytes.Equal(deckGUID, make([]byte, 16)) && alias == nil {
		query, qargs = "SELECT guid FROM player_card_decks WHERE userid=? AND guid=? AND system_id=?", []any{user, deckGUID, deckID}
	} else {
		query, qargs = "SELECT guid FROM player_card_decks WHERE userid=? AND system_id=?", []any{user, deckID}
	}
	err = tx.QueryRow(query, qargs...).Scan(&deck)
	switch {
	case errors.Is(err, sql.ErrNoRows):
		if !bytes.Equal(deckGUID, make([]byte, 16)) && alias == nil {
			return nil, errCardAction
		}
		deck = alias
		if deck == nil {
			deck = cardGUID()
		}
		if _, err = tx.Exec("INSERT INTO player_card_decks(userid,guid,system_id,created_at) VALUES(?,?,?,?)", user, deck, deckID, now); err != nil {
			return nil, err
		}
	case err != nil:
		return nil, err
	}
	var slot []byte
	if err = tx.QueryRow("SELECT card_guid FROM player_card_slots WHERE userid=? AND deck_guid=? AND item_id=?", user, deck, card.item).Scan(&slot); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	var retired [][]byte
	if card.state == "album" {
		if !bytes.Equal(card.deck, deck) || !bytes.Equal(slot, cardGUIDArg) {
			return nil, errCardAction
		}
	} else {
		if slot != nil {
			var sealed int
			if err = tx.QueryRow("SELECT count(*) FROM player_card_deck_claims WHERE userid=? AND deck_guid=?", user, deck).Scan(&sealed); err != nil {
				return nil, err
			}
			old, err := loadCard(tx, user, slot)
			if err != nil {
				return nil, err
			}
			if sealed == 0 || old == nil || old.state != "album" || !bytes.Equal(old.deck, deck) {
				return nil, errCardAction
			}
			// A laminated slot keeps its card out of sale when replaced.
			retired = append(retired, old.guid)
			if _, err = tx.Exec("UPDATE player_card_states SET state='unavailable',deck_guid=NULL,updated_at=?,reason='sealed_replaced' WHERE userid=? AND guid=?", now, user, old.guid); err != nil {
				return nil, err
			}
			if _, err = tx.Exec("DELETE FROM player_card_slots WHERE userid=? AND card_guid=?", user, old.guid); err != nil {
				return nil, err
			}
		}
		if _, err = tx.Exec("INSERT INTO player_card_slots(userid,deck_guid,item_id,card_guid) VALUES(?,?,?,?)", user, deck, card.item, cardGUIDArg); err != nil {
			return nil, err
		}
		if _, err = tx.Exec("UPDATE player_card_states SET state='album',deck_guid=?,updated_at=?,reason='player_collect' WHERE userid=? AND guid=?", deck, now, user, cardGUIDArg); err != nil {
			return nil, err
		}
	}
	var removed [][]byte
	if alias != nil && !bytes.Equal(alias, deck) {
		removed = append(removed, alias)
	}
	return s.cardUpdate(tx, user, [][]byte{deck, cardGUIDArg}, append(removed, retired...), false, false)
}

func (s *service) removeCard(tx *sql.Tx, user int64, args []byte, now int64) ([]byte, error) {
	a := newCardArgs(args, 1)
	g := bytes.Clone(a.guid(false))
	if !a.finish() {
		return nil, errCardAction
	}
	card, err := loadCard(tx, user, g)
	if err != nil {
		return nil, err
	}
	if card == nil {
		return nil, errCardAction
	}
	var changed [][]byte
	if card.state == "album" {
		var sealed, slot int
		if err = tx.QueryRow("SELECT count(*) FROM player_card_deck_claims WHERE userid=? AND deck_guid=?", user, card.deck).Scan(&sealed); err != nil {
			return nil, err
		}
		if err = tx.QueryRow("SELECT count(*) FROM player_card_slots WHERE userid=? AND deck_guid=? AND card_guid=? AND item_id=?", user, card.deck, g, card.item).Scan(&slot); err != nil {
			return nil, err
		}
		if sealed > 0 || slot == 0 {
			return nil, errCardAction
		}
		changed = append(changed, card.deck)
		if _, err = tx.Exec("DELETE FROM player_card_slots WHERE userid=? AND card_guid=?", user, g); err != nil {
			return nil, err
		}
		if _, err = tx.Exec("UPDATE player_card_states SET state='pending',deck_guid=NULL,updated_at=?,reason='player_remove' WHERE userid=? AND guid=?", now, user, g); err != nil {
			return nil, err
		}
	}
	return s.cardUpdate(tx, user, append(changed, g), nil, false, false)
}

func (s *service) sealDeck(tx *sql.Tx, user int64, args []byte, now int64) ([]byte, error) {
	a := newCardArgs(args, 1)
	g := bytes.Clone(a.guid(false))
	if !a.finish() {
		return nil, errCardAction
	}
	var system string
	if err := tx.QueryRow("SELECT system_id FROM player_card_decks WHERE userid=? AND guid=?", user, g).Scan(&system); err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			return nil, errCardAction
		}
		return nil, err
	}
	def := cardDecks.decks[system]
	album, err := albumCards(tx, user)
	if err != nil {
		return nil, err
	}
	owned := map[string]bool{}
	for _, c := range album {
		if bytes.Equal(c.deck, g) {
			owned[c.item] = true
		}
	}
	complete := len(def.Cards) > 0 && len(owned) == len(def.Cards)
	for _, id := range def.Cards {
		complete = complete && owned[id]
	}
	if err := loadAwardData(filepath.Dir(s.catalog.dir)); err != nil {
		return nil, err
	}
	valid := len(def.Rewards) > 0 && def.Points == 1
	for _, id := range def.Rewards {
		valid = valid && awardData.known[id]
	}
	if !complete || !valid {
		return nil, errCardAction
	}
	res, err := tx.Exec("INSERT OR IGNORE INTO player_card_deck_claims VALUES(?,?,?,?)", user, system, g, now)
	if err != nil {
		return nil, err
	}
	fresh, _ := res.RowsAffected()
	if fresh == 1 {
		if _, err = tx.Exec("INSERT INTO skill_point_rewards VALUES(?,'card_deck',?,1,?)", user, system, now); err != nil {
			return nil, err
		}
		for _, id := range def.Rewards {
			if err = grantProfileAward(tx, user, "card_deck:"+system+":"+id, id, now, "card_deck"); err != nil {
				return nil, err
			}
		}
	}
	return s.cardUpdate(tx, user, [][]byte{g}, nil, true, fresh == 1)
}

func contains(list []string, v string) bool {
	for _, x := range list {
		if x == v {
			return true
		}
	}
	return false
}
