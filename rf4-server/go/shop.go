package main

import (
	"bytes"
	"database/sql"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"
)

//go:embed shop_rules.json.gz
var shopRulesData []byte

type offer struct {
	ID           string
	Silver, Gold int64
	Stock        int32
}

func (o *offer) UnmarshalJSON(raw []byte) error {
	var fields []json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		return err
	}
	if len(fields) != 4 {
		return errors.New("invalid shelf row")
	}
	for i, v := range []any{&o.ID, &o.Silver, &o.Gold, &o.Stock} {
		if err := json.Unmarshal(fields[i], v); err != nil {
			return err
		}
	}
	if len(o.ID) == 0 || len(o.ID) > 254 {
		return errors.New("invalid shelf item ID")
	}
	return nil
}

type shopItem struct {
	Brand, Deliver string
	Qty, Length    int
	Stack          bool
}
type shopConfig struct {
	Key            string
	Allow, Deny    []string
	Custom         bool
	Tickets, House []offer
}
type shopRules struct {
	Items       map[string]shopItem
	Shops       map[string]shopConfig
	Custom      []offer
	Prefix      [][2]string
	Exceptions  []string
	Prices      map[string][3]int64
	Context     string
	PriceOffset int
	receipt     []byte
}

var shopMetadata = sync.OnceValues(func() (*shopRules, error) {
	var rules shopRules
	if err := decodeGzipJSON(shopRulesData, &rules); err != nil {
		return nil, err
	}
	b, err := hex.DecodeString(rules.Context)
	if err != nil || rules.PriceOffset < 0 || rules.PriceOffset+8 > len(b) {
		return nil, errors.New("invalid purchase context")
	}
	rules.receipt = b
	return &rules, nil
})

type shopCatalog struct {
	stamp  time.Time
	Stores map[string][]offer
}

func (c *catalog) shopData() (map[string][]offer, error) {
	path := filepath.Join(filepath.Dir(c.dir), "store_items.json")
	c.mu.Lock()
	defer c.mu.Unlock()
	info, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	if !info.ModTime().Equal(c.shops.stamp) {
		b, err := os.ReadFile(path)
		if err != nil {
			return nil, err
		}
		var next shopCatalog
		if err = json.Unmarshal(b, &next); err != nil {
			return nil, err
		}
		if len(next.Stores) == 0 {
			return nil, errors.New("missing shelves")
		}
		next.stamp = info.ModTime()
		c.shops = next
	}
	return c.shops.Stores, nil
}
func (r *shopRules) config(name string) shopConfig {
	if cfg, ok := r.Shops[name]; ok {
		return cfg
	}
	if name == "" || strings.HasPrefix(name, "housestore") {
		return shopConfig{}
	}
	for _, p := range r.Prefix {
		if strings.HasPrefix(name, p[0]) {
			return r.Shops[p[1]]
		}
	}
	if strings.Contains(name, "_admin") {
		return r.Shops["admin_01"]
	}
	return r.Shops["fishingstore_012"]
}
func (r *shopRules) allowed(cfg shopConfig, id string) bool {
	item, ok := r.Items[id]
	return ok && (len(cfg.Allow) == 0 || slices.Contains(cfg.Allow, item.Brand)) && (!slices.Contains(cfg.Deny, item.Brand) || slices.Contains(r.Exceptions, id))
}
func (r *shopRules) offers(stores map[string][]offer, name string, cfg shopConfig) []offer {
	if cfg.House != nil {
		return cfg.House
	}
	var rows []offer
	seen := map[string]bool{}
	if !strings.HasPrefix(name, "rentbike") {
		for _, o := range stores[cfg.Key] {
			if r.allowed(cfg, o.ID) {
				rows = append(rows, o)
				seen[o.ID] = true
			}
		}
		if cfg.Custom {
			for _, o := range r.Custom {
				if !seen[o.ID] {
					rows = append(rows, o)
					seen[o.ID] = true
				}
			}
		}
	}
	for _, o := range cfg.Tickets {
		if !seen[o.ID] {
			rows = append(rows, o)
		}
	}
	return rows
}
func shelfPayload(tx *sql.Tx, key string, offers []offer, period int64) ([]byte, error) {
	sold := map[string]int32{}
	rows, err := tx.Query("SELECT item,sold FROM shop_stock WHERE shelf=? AND period=?", key, period)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var id string
		var n int32
		if err = rows.Scan(&id, &n); err != nil {
			return nil, err
		}
		sold[id] = n
	}
	if err = rows.Err(); err != nil {
		return nil, err
	}
	if len(offers) > math.MaxUint16 {
		return nil, errors.New("商店条目超出范围。")
	}
	b := le.AppendUint16([]byte{3, 3, '1', '4', '0'}, uint16(len(offers)))
	for _, o := range offers {
		stock := max(0, o.Stock-sold[o.ID])
		b = append(b, object(501)...)
		b = append(b, byte(len(o.ID)))
		b = append(b, o.ID...)
		b = le.AppendUint64(b, uint64(o.Silver))
		if stock == 0 {
			o.Gold = 0
		}
		b = le.AppendUint64(b, uint64(o.Gold))
		b = le.AppendUint32(b, uint32(stock))
	}
	return b, nil
}

func parseShop(sub byte, b []byte) (shop, item string, price int64, ok bool) {
	if len(b) < 2 || b[1] != 0 {
		return
	}
	count := 1
	if sub != 1 {
		count = 3
	}
	if int(b[0]) != count {
		return
	}
	rest := b[2:]
	for i := 0; i < min(count, 2); i++ {
		if len(rest) < 2 || rest[0] != 20 {
			return
		}
		n := int(rest[1])
		if n == 0 || n == 255 || len(rest) < 2+n {
			return
		}
		id := string(rest[2 : 2+n])
		rest = rest[2+n:]
		if i == 0 {
			shop = id
		} else {
			item = id
		}
	}
	if count == 3 {
		if len(rest) < 9 || rest[0] != 17 {
			return
		}
		price = int64(le.Uint64(rest[1:]))
		rest = rest[9:]
	}
	ok = len(rest) == 0 || len(rest) == 1 && rest[0] <= 1
	return
}

var declinedPurchase = []byte{1, 0x24, 3, 0, 0, 255, 0, 0, 0}

func (s *service) shopCall(user int64, sub byte, args []byte, now time.Time) ([]byte, []serverPush, error) {
	shop, id, price, ok := parseShop(sub, args)
	if !ok {
		if sub != 1 {
			return declinedPurchase, nil, nil
		}
		return nil, nil, errors.New("商店请求参数无效。")
	}
	rules, err := shopMetadata()
	if err != nil {
		return nil, nil, err
	}
	stores, err := s.catalog.shopData()
	if err != nil {
		return nil, nil, err
	}
	cfg := rules.config(shop)
	offers := rules.offers(stores, shop, cfg)
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, nil, err
	}
	defer tx.Rollback()
	period := now.Unix() / 600
	if sub == 1 {
		b, err := shelfPayload(tx, cfg.Key, offers, period)
		return b, nil, err
	}
	if cfg.Key == "" || cfg.House != nil || price <= 0 {
		return declinedPurchase, nil, nil
	}
	var quote offer
	for _, o := range offers {
		if o.ID == id {
			quote = o
			break
		}
	}
	if quote.ID == "" && rules.allowed(cfg, id) {
		p := rules.Prices[id]
		quote = offer{id, p[0], p[1], 9999}
	}
	currency := "money"
	expected := quote.Silver
	recorded := price
	if sub == 3 {
		currency = "gold"
		expected = quote.Gold
		recorded = 0
	}
	meta := rules.Items[id]
	delivered := meta.Deliver
	if delivered == "" {
		delivered = id
	}
	tpl := s.catalog.backpack.Factory[delivered]
	if expected != price || quote.Stock <= 0 || tpl == nil {
		return declinedPurchase, nil, nil
	}
	if !strings.HasPrefix(id, "ticket_boat") && !strings.HasPrefix(id, "ticket_quad") {
		res, err := tx.Exec(`INSERT INTO shop_stock(shelf,item,period,sold) VALUES(?,?,?,1) ON CONFLICT(shelf,item) DO UPDATE
            SET period=excluded.period,sold=CASE WHEN period=excluded.period THEN sold+1 ELSE 1 END
            WHERE period!=excluded.period OR sold<?`, cfg.Key, id, period, quote.Stock)
		if err != nil {
			return nil, nil, err
		}
		n, err := res.RowsAffected()
		if err != nil {
			return nil, nil, err
		}
		if n == 0 {
			return declinedPurchase, nil, nil
		}
	}
	var money, gold int64
	var starter string
	err = tx.QueryRow("UPDATE accounts SET "+currency+"="+currency+"-? WHERE userid=? AND "+currency+">=? RETURNING money,gold,starter_bait", price, user, price).Scan(&money, &gold, &starter)
	if err == sql.ErrNoRows {
		return declinedPurchase, nil, nil
	}
	if err != nil {
		return nil, nil, err
	}
	if starter != "bloodworm" {
		starter = "worm_01"
	}
	if err = s.prepareBaits(tx, user, starter); err != nil {
		return nil, nil, err
	}
	elements, err := s.deliverPurchase(tx, user, tpl, meta, recorded, now.Unix())
	if err != nil {
		return nil, nil, err
	}
	ctx := bytes.Clone(rules.receipt)
	le.PutUint64(ctx[rules.PriceOffset:], uint64(price))
	first := elements[0]
	if tpl.Context >= len(first) || first[tpl.Context] != 0 {
		return nil, nil, errors.New("购买物品回执格式无效。")
	}
	receipt := append(object(804), byte(len(id)))
	receipt = append(receipt, id...)
	receipt = append(receipt, 3, 2, '6', '1', 1, 0)
	receipt = append(receipt, first[:tpl.Context]...)
	receipt = append(receipt, ctx...)
	receipt = append(receipt, first[tpl.Context+1:]...)
	receipt = append(receipt, 0, 0)
	pushes := []serverPush{walletPush(money, gold), itemsPush(elements)}
	if err = tx.Commit(); err != nil {
		return nil, nil, err
	}
	return receipt, pushes, nil
}

func itemsPush(elements [][]byte) serverPush {
	b := le.AppendUint16([]byte{3, 2, '6', '1'}, uint16(len(elements)))
	for _, el := range elements {
		b = append(b, el...)
	}
	return serverPush{4, 22, append(b, 1)}
}

func (s *service) deliverPurchase(tx *sql.Tx, user int64, t *backpackTemplate, m shopItem, paid, now int64) ([][]byte, error) {
	qty, count := max(1, m.Qty), max(1, m.Length)
	if m.Length > 0 {
		qty = 1
	}
	if qty > math.MaxUint16 {
		return nil, errors.New("购买数量过大。")
	}
	if m.Stack {
		count, qty = qty, 1
	}
	var existing []byte
	if m.Stack {
		var old int64
		var err error
		existing, old, err = freeShopStack(tx, user, t.ID)
		if err != nil {
			return nil, err
		}
		if old > math.MaxInt32-int64(count) {
			return nil, errors.New("物品数量超出范围。")
		}
		count += int(old)
	}
	elements := make([][]byte, 0, qty)
	for range qty {
		g := existing
		created := now
		var err error
		if g == nil {
			g = randomBytes(16)
			_, err = tx.Exec("INSERT INTO inventory(userid,guid,item_id,count,price,bought_at) VALUES(?,?,?,?,?,?)", user, g, t.ID, count, paid, now)
		} else {
			err = tx.QueryRow("UPDATE inventory SET count=?,price=? WHERE userid=? AND guid=? RETURNING bought_at", count, paid, user, g).Scan(&created)
		}
		if err != nil {
			return nil, err
		}
		i := packItem{t, string(g), int64(count), created, true, false}
		el, err := s.inventoryElement(tx, user, i, nil, false)
		if err != nil {
			return nil, err
		}
		elements = append(elements, el)
	}
	return elements, nil
}

func freeShopStack(tx *sql.Tx, user int64, id string) ([]byte, int64, error) {
	mounted, err := mountedGUIDs(tx, user)
	if err != nil {
		return nil, 0, err
	}
	tables, err := tx.Query("SELECT name FROM sqlite_master WHERE type='table'")
	if err != nil {
		return nil, 0, err
	}
	defer tables.Close()
	where := ""
	for tables.Next() {
		var name string
		if err = tables.Scan(&name); err != nil {
			return nil, 0, err
		}
		if _, ok := baitMetaColumns[name]; ok {
			where += " AND NOT EXISTS(SELECT 1 FROM " + name + " m WHERE m.userid=i.userid AND m.guid=i.guid)"
		}
		if name == "fishing_tour_assets" {
			where += " AND NOT EXISTS(SELECT 1 FROM fishing_tour_assets a WHERE a.userid=i.userid AND a.asset_guid=i.guid)"
		}
	}
	if err = tables.Err(); err != nil {
		return nil, 0, err
	}
	rows, err := tx.Query("SELECT guid,count FROM inventory i WHERE userid=? AND item_id=? AND count>0 AND used_at=0"+where+" ORDER BY count DESC,id", user, id)
	if err != nil {
		return nil, 0, err
	}
	defer rows.Close()
	for rows.Next() {
		var g []byte
		var n int64
		if err = rows.Scan(&g, &n); err != nil {
			return nil, 0, err
		}
		if !mounted[string(g)] {
			return g, n, nil
		}
	}
	return nil, 0, rows.Err()
}
