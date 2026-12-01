package main

import (
	"crypto/rand"
	"database/sql"
	"encoding/binary"
	"encoding/json"
	"errors"
	"math"
	"math/big"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

// Card tables share the account database with the Python baseline
// (rf4state.carddrops and rf4state.cardstorage).
const cardSchema = `CREATE TABLE IF NOT EXISTS catch_card_rolls(userid INTEGER NOT NULL,fish_guid BLOB NOT NULL,grade INTEGER NOT NULL,
    tier TEXT NOT NULL,probability REAL NOT NULL,roll REAL NOT NULL,item_id TEXT,item_guid BLOB,awarded_at INTEGER NOT NULL,
    species TEXT,storage TEXT NOT NULL DEFAULT 'inventory',legacy_item_id TEXT,PRIMARY KEY(userid,fish_guid));
    CREATE TABLE IF NOT EXISTS player_fish_cards(userid INTEGER NOT NULL,fish_guid BLOB NOT NULL CHECK(length(fish_guid)=16),
    guid BLOB NOT NULL CHECK(length(guid)=16),item_id TEXT NOT NULL,species TEXT NOT NULL,weight_g INTEGER NOT NULL CHECK(weight_g>0),
    length_m REAL,grade INTEGER,rarity INTEGER,bait TEXT,place TEXT,caught_at REAL,acquired_at INTEGER NOT NULL,source TEXT NOT NULL,
    PRIMARY KEY(userid,fish_guid),UNIQUE(userid,guid));
    CREATE INDEX IF NOT EXISTS idx_fish_cards_species ON player_fish_cards(userid,species);
    CREATE TABLE IF NOT EXISTS player_card_deck_claims(userid INTEGER NOT NULL,system_id TEXT NOT NULL,
    deck_guid BLOB NOT NULL CHECK(length(deck_guid)=16),sealed_at INTEGER NOT NULL CHECK(sealed_at>0),
    PRIMARY KEY(userid,system_id),UNIQUE(userid,deck_guid));
    CREATE TABLE IF NOT EXISTS player_card_states(userid INTEGER NOT NULL,guid BLOB NOT NULL CHECK(length(guid)=16),
    state TEXT NOT NULL CHECK(state IN ('pending','album','sold','unavailable','conflict')),
    deck_guid BLOB CHECK(deck_guid IS NULL OR length(deck_guid)=16),updated_at INTEGER NOT NULL CHECK(updated_at>=0),
    reason TEXT NOT NULL,PRIMARY KEY(userid,guid),
    CHECK((state='album' AND deck_guid IS NOT NULL) OR (state<>'album' AND deck_guid IS NULL)));
    CREATE INDEX IF NOT EXISTS idx_player_card_states_owner ON player_card_states(userid,state);
    CREATE TABLE IF NOT EXISTS player_card_sales(userid INTEGER NOT NULL,guid BLOB NOT NULL CHECK(length(guid)=16),
    item_id TEXT NOT NULL,amount_cents INTEGER NOT NULL CHECK(amount_cents>=0),sold_at INTEGER NOT NULL CHECK(sold_at>=0),
    PRIMARY KEY(userid,guid));
    CREATE TABLE IF NOT EXISTS player_card_decks(userid INTEGER NOT NULL,guid BLOB NOT NULL CHECK(length(guid)=16),
    system_id TEXT NOT NULL,created_at INTEGER NOT NULL CHECK(created_at>=0),PRIMARY KEY(userid,guid),UNIQUE(userid,system_id));
    CREATE TABLE IF NOT EXISTS player_card_slots(userid INTEGER NOT NULL,deck_guid BLOB NOT NULL CHECK(length(deck_guid)=16),
    item_id TEXT NOT NULL,card_guid BLOB NOT NULL CHECK(length(card_guid)=16),PRIMARY KEY(userid,deck_guid,item_id),UNIQUE(userid,card_guid));
    CREATE TABLE IF NOT EXISTS player_card_requests(userid INTEGER NOT NULL,request_id TEXT NOT NULL,command TEXT NOT NULL,
    fingerprint BLOB NOT NULL CHECK(length(fingerprint)=32),touched_guids BLOB NOT NULL CHECK(length(touched_guids)%16=0),
    PRIMARY KEY(userid,request_id));`

// cardRandom and cardGUID are the baseline's SystemRandom and uuid4; tests
// replace them with the baseline's recorded values.
var (
	cardRandom = func() float64 {
		var b [8]byte
		_, _ = rand.Read(b[:])
		return float64(binary.LittleEndian.Uint64(b[:])>>11) / (1 << 53)
	}
	cardGUID = func() []byte {
		b := make([]byte, 16)
		_, _ = rand.Read(b)
		b[6] = b[6]&0x0f | 0x40
		b[8] = b[8]&0x3f | 0x80
		return b
	}
)

type cardData struct {
	once    sync.Once
	err     error
	species map[string]string // caught species (dots as underscores) -> card item
	native  map[string]string // card item -> its native fish species
	defs    map[string][]int64
}

var cardTables cardData

func (c *cardData) load(dir string) error {
	c.once.Do(func() {
		var raw struct {
			Cards map[string]struct{ Species string }
		}
		data, err := os.ReadFile(filepath.Join(dir, "card_collection_defs.json"))
		if err == nil {
			err = json.Unmarshal(data, &raw)
		}
		if err == nil {
			data, err = os.ReadFile(filepath.Join(dir, "item_defs.json"))
		}
		if err == nil {
			err = json.Unmarshal(data, &c.defs)
		}
		if err != nil {
			c.err = err
			return
		}
		c.species, c.native = map[string]string{}, map[string]string{}
		for item, e := range raw.Cards {
			c.species[strings.ReplaceAll(e.Species, ".", "_")] = item
			c.native[item] = e.Species
		}
	})
	return c.err
}

type cardRules struct {
	Schema        int                    `json:"schema_version"`
	Enabled       *bool                  `json:"enabled"`
	Mapping       string                 `json:"mapping"`
	Cards         json.RawMessage        `json:"cards"`
	Probabilities map[string]json.Number `json:"probabilities"`
}

// readCardRules is carddrops.load_rules; it is read per catch so edits apply.
func readCardRules(dir string) (map[string]pyDec, bool, error) {
	data, err := os.ReadFile(filepath.Join(dir, "card_drop_rules.json"))
	if err != nil {
		return nil, false, err
	}
	var r cardRules
	d := json.NewDecoder(strings.NewReader(string(data)))
	d.UseNumber()
	if err = d.Decode(&r); err != nil {
		return nil, false, err
	}
	if r.Schema != 2 || r.Enabled == nil || r.Mapping != "caught_species" || r.Cards != nil || len(r.Probabilities) != 3 {
		return nil, false, errors.New("invalid card drop rules")
	}
	out := map[string]pyDec{}
	for _, tier := range []string{"ordinary", "trophy", "super"} {
		n, ok := r.Probabilities[tier]
		if !ok {
			return nil, false, errors.New("card drops require ordinary, trophy and super probabilities")
		}
		v, ok := pyDecJSON(n)
		if !ok || v.rat().Sign() < 0 || v.rat().Cmp(big.NewRat(1, 1)) > 0 {
			return nil, false, errors.New("card drop probabilities must be between 0 and 1")
		}
		out[tier] = v
	}
	return out, *r.Enabled, nil
}

type cardReward struct {
	guid   []byte
	object []byte
}

// rollCatchCard is carddrops.award_catch: one roll per landed fish, misses
// included. A won card waits in the profile's pending storage.
func (s *service) rollCatchCard(tx *sql.Tx, user int64, fish *biteFish, place string, now int64) (*cardReward, error) {
	dir := filepath.Dir(s.catalog.dir)
	var prior int
	if err := tx.QueryRow("SELECT count(*) FROM catch_card_rolls WHERE userid=? AND fish_guid=?", user, fish.GUID).Scan(&prior); err != nil || prior > 0 {
		return nil, err
	}
	if err := cardTables.load(dir); err != nil {
		return nil, err
	}
	probabilities, enabled, err := readCardRules(dir)
	if err != nil {
		return nil, err
	}
	economy, err := s.catalog.market.load()
	if err != nil {
		return nil, err
	}
	grade := gradeCode(economy, place, fish.Species, fish.WeightG)
	tier := "ordinary"
	switch grade {
	case 4:
		tier = "super"
	case 3:
		tier = "trophy"
	}
	probability := pyDecInt(0)
	if enabled {
		probability = probabilities[tier]
	}
	roll := cardRandom()
	if !(roll >= 0 && roll < 1) {
		return nil, errors.New("random value must be below 1")
	}
	rollDec, _ := pyDecString(pyRepr(roll))
	var item any
	var itemGUID any
	storage := "none"
	var reward *cardReward
	if rollDec.rat().Cmp(probability.rat()) < 0 {
		if id, ok := cardTables.species[strings.ReplaceAll(fish.Species, ".", "_")]; ok {
			item, storage = id, "pending"
			guid := cardGUID()
			itemGUID = guid
			if reward, err = s.storeCatchCard(tx, user, fish, guid, id, grade, place, now); err != nil {
				return nil, err
			}
		}
	}
	probFloat, _ := probability.rat().Float64()
	_, err = tx.Exec(`INSERT INTO catch_card_rolls(userid,fish_guid,grade,tier,probability,roll,item_id,item_guid,awarded_at,species,storage)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)`, user, fish.GUID, grade, tier, probFloat, roll, item, itemGUID, now, fish.Species, storage)
	return reward, err
}

// storeCatchCard saves the card's provenance from the catch ledger and
// history, registers it as pending and builds its 11301 object.
func (s *service) storeCatchCard(tx *sql.Tx, user int64, fish *biteFish, guid []byte, item string, grade int, place string, now int64) (*cardReward, error) {
	var lengthM, caughtAt sql.NullFloat64
	var rarity sql.NullInt64
	var bait sql.NullString
	err := tx.QueryRow("SELECT length_m,rarity,bait,caught_at FROM catch_history WHERE userid=? AND guid=?", user, fish.GUID).Scan(&lengthM, &rarity, &bait, &caughtAt)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	var ledgerAt sql.NullInt64
	if err = tx.QueryRow("SELECT awarded_at FROM catch_xp_awards WHERE userid=? AND guid=?", user, fish.GUID).Scan(&ledgerAt); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	var caught any = now
	switch {
	case caughtAt.Valid:
		caught = caughtAt.Float64
	case ledgerAt.Valid:
		caught = ledgerAt.Int64
	}
	if _, err = tx.Exec(`INSERT INTO player_fish_cards(userid,fish_guid,guid,item_id,species,weight_g,length_m,grade,rarity,bait,place,
        caught_at,acquired_at,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'catch_drop')`, user, fish.GUID, guid, item, fish.Species, fish.WeightG,
		lengthM, grade, rarity, bait, nullable(place), caught, now); err != nil {
		return nil, err
	}
	if _, err = tx.Exec("INSERT INTO player_card_states(userid,guid,state,updated_at,reason) VALUES(?,?,'pending',?,'catch_drop')", user, guid, now); err != nil {
		return nil, err
	}
	row, err := loadCard(tx, user, guid)
	if err != nil || row == nil {
		return nil, errors.Join(err, errors.New("saved card is missing"))
	}
	out, err := s.cardElement(*row, nil)
	if err != nil {
		return nil, err
	}
	return &cardReward{guid: guid, object: out}, nil
}

// cardRow is a saved card instance with its ownership state.
type cardRow struct {
	guid, fishGUID, deck []byte
	item, species, state string
	weight, acquired     int64
	length               sql.NullFloat64
	grade, rarity        sql.NullInt64
	bait, place          sql.NullString
	caught               sql.NullFloat64
}

const cardInstanceQuery = `SELECT p.guid,p.fish_guid,s.deck_guid,p.item_id,p.species,s.state,p.weight_g,p.acquired_at,p.length_m,p.grade,p.rarity,
    p.bait,p.place,p.caught_at FROM player_fish_cards p JOIN player_card_states s ON s.userid=p.userid AND s.guid=p.guid`

func scanCard(scan func(...any) error) (cardRow, error) {
	var c cardRow
	err := scan(&c.guid, &c.fishGUID, &c.deck, &c.item, &c.species, &c.state, &c.weight, &c.acquired, &c.length, &c.grade, &c.rarity,
		&c.bait, &c.place, &c.caught)
	return c, err
}

// loadCard is cardstorage.get_instance: an owned pending or album card.
func loadCard(tx *sql.Tx, user int64, guid []byte) (*cardRow, error) {
	c, err := scanCard(tx.QueryRow(cardInstanceQuery+" WHERE p.userid=? AND p.guid=? AND s.state IN ('pending','album')", user, guid).Scan)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &c, nil
}

// cardElement is cardcollection.card_object: DTO11301 wrapping the caught
// fish (container 4 under the card), in personal storage 18 under its deck.
func (s *service) cardElement(c cardRow, deck []byte) ([]byte, error) {
	if err := cardTables.load(filepath.Dir(s.catalog.dir)); err != nil {
		return nil, err
	}
	economy, err := s.catalog.market.load()
	if err != nil {
		return nil, err
	}
	rarity := c.rarity
	if !rarity.Valid {
		rarity = sql.NullInt64{Valid: true}
	}
	f := keepnetFish{guid: c.fishGUID, species: cardTables.native[c.item], bait: c.bait.String, place: c.place.String, weight: int32(c.weight),
		length: c.length.Float64, size: int(c.grade.Int64), rarity: rarity, caught: c.caught.Float64}
	source, err := f.elementIn(economy, fishRevision(), keepnetDefaults, c.guid, 4)
	if err != nil {
		return nil, err
	}
	def := cardTables.defs[c.item]
	if len(def) < 3 || def[0] < 0 || def[0] > math.MaxInt32 {
		return nil, errors.New("unknown card item definition")
	}
	// Source fish, GUID, deck parent, personal storage 18, definition, full
	// condition, ticks, acquisition time, kind, then empty fields.
	out := append(object(11301), source...)
	out = append(out, c.guid...)
	if len(deck) == 16 {
		out = append(append(out, 1), deck...)
	} else {
		out = append(out, 0)
	}
	out = append(out, 18)
	out = le.AppendUint32(out, uint32(def[0]))
	out = le.AppendUint32(out, math.Float32bits(1))
	out = le.AppendUint32(out, math.Float32bits(1))
	out = le.AppendUint64(out, fishRevision())
	out = le.AppendUint64(out, catchFiletime(float64(c.acquired)))
	out = le.AppendUint32(out, uint32(def[2])|0x800)
	return append(out, 0, 0, 0, 0, 0, 0, 0, 0), nil
}
