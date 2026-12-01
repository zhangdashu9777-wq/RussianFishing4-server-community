package main

import (
	"bytes"
	"compress/gzip"
	"database/sql"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/google/uuid"
	"math"
	"sync"
)

//go:embed backpack_data.json
var backpackData []byte

type backpackTemplate struct {
	Context                                      int
	Hooks                                        map[int][]int
	Owners                                       []int
	Parts                                        map[string][]int
	Bait                                         bool
	Rod                                          *rodLayout
	Raw                                          []byte
	ID                                           string
	GUID, Count, Parent, Slot, Modified, Created int
	AfterOwned                                   bool `json:"after_owned"`
}

type backpackCatalog struct {
	Info, Body, ReelPrefix []byte
	Mounts                 map[int]struct{ Default, Mask int32 }
	Starter                map[string][]*backpackTemplate
	Factory                map[string]*backpackTemplate
}

type packItem struct {
	tpl     *backpackTemplate
	guid    string
	count   int64
	created int64
	owned   bool
	flat    bool // a 803 receipt's element (keep_nested=False)
}

func (i packItem) element(equipped map[int]string, body []byte) ([]byte, error) {
	t := i.tpl
	if t == nil {
		return nil, errors.New("该存档物品的详情格式尚未迁移。")
	}
	b := bytes.Clone(t.Raw)
	copy(b[t.GUID:], i.guid)
	if t.Count >= 0 && i.count >= 0 {
		if i.count > math.MaxInt32 {
			return nil, errors.New("物品数量超出协议范围。")
		}
		le.PutUint32(b[t.Count:], uint32(i.count))
	}
	if i.owned {
		for _, off := range t.Owners {
			copy(b[off:], i.guid)
		}
		for slot, offsets := range t.Hooks {
			part := uuid.NewSHA1(uuid.NameSpaceOID, []byte(fmt.Sprintf("%x/lurehook/%d", i.guid, slot)))
			for _, off := range offsets {
				copy(b[off:], part[:])
			}
		}
		for path, offsets := range t.Parts {
			part := uuid.NewSHA1(uuid.NameSpaceOID, []byte(fmt.Sprintf("%x/part%s", i.guid, path)))
			for _, off := range offsets {
				copy(b[off:], part[:])
			}
		}
		stamp := uint64(i.created) * 10_000_000
		le.PutUint64(b[t.Created:], 116444736000000000+stamp)
		le.PutUint64(b[t.Modified:], 621355968000000000+stamp)
	}
	if t.Slot != 0 {
		oldSize := 1
		if b[t.Parent] == 1 {
			oldSize += 16
		}
		parent := []byte{0}
		if equipped[t.Slot] == i.guid {
			parent = append([]byte{1}, body...)
		}
		b = append(append(b[:t.Parent:t.Parent], parent...), b[t.Parent+oldSize:]...)
	}
	return b, nil
}

// Read all three sources in the same snapshot. A materialized bait can have
// both a discarded template and a live inventory row with the same GUID.
func (s *service) backpackItems(tx *sql.Tx, user int64) ([]packItem, error) {
	return s.readBackpack(tx, user, true)
}

func (s *service) readBackpack(tx *sql.Tx, user int64, prepareBaits bool) ([]packItem, error) {
	a := &s.catalog.backpack
	var bait string
	if err := tx.QueryRow("SELECT starter_bait FROM accounts WHERE userid=?", user).Scan(&bait); err != nil {
		return nil, err
	}
	if bait != "bloodworm" {
		bait = "worm_01"
	}
	if prepareBaits {
		if err := s.prepareBaits(tx, user, bait); err != nil {
			return nil, err
		}
	}
	counts := map[string]int64{}
	rows, err := tx.Query(`SELECT guid,count FROM template_count WHERE userid=? UNION ALL SELECT guid,0 FROM discarded WHERE userid=?`, user, user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var guid []byte
		var n int64
		if err = rows.Scan(&guid, &n); err != nil {
			return nil, err
		}
		counts[string(guid)] = n
	}
	if err = rows.Err(); err != nil {
		return nil, err
	}
	owned := map[string]packItem{}
	var order []string
	rows, err = tx.Query("SELECT guid,item_id,count,bought_at FROM inventory WHERE userid=? ORDER BY id", user)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var guid []byte
		var id string
		var i packItem
		if err = rows.Scan(&guid, &id, &i.count, &i.created); err != nil {
			return nil, err
		}
		if len(guid) != 16 {
			return nil, errors.New("背包存档的物品标识无效。")
		}
		i.guid = string(guid)
		i.owned = true
		i.tpl = a.Factory[id]
		if _, ok := owned[i.guid]; !ok {
			order = append(order, i.guid)
		}
		owned[i.guid] = i
	}
	if err = rows.Err(); err != nil {
		return nil, err
	}
	var out []packItem
	for _, t := range a.Starter[bait] {
		if t.AfterOwned {
			continue
		}
		guid := string(t.Raw[t.GUID : t.GUID+16])
		n, ok := counts[guid]
		if ok && n <= 0 {
			continue
		}
		if !ok {
			n = -1
		}
		if i, ok := owned[guid]; ok {
			out = append(out, i)
			delete(owned, guid)
		} else {
			out = append(out, packItem{tpl: t, guid: guid, count: n})
		}
	}
	for _, guid := range order {
		if i, ok := owned[guid]; ok {
			out = append(out, i)
		}
	}
	return out, nil
}

func (s *service) storageCall(user int64, sub byte, args []byte) ([]byte, error) {
	invalid := errors.New("容器请求参数无效。")
	if len(args) < 8 || args[1] != 0 || args[2] != 13 || args[len(args)-1] > 1 {
		return nil, invalid
	}
	container := le.Uint32(args[3:])
	if container != 0 && container != 5 && container != cardContainer {
		return nil, errors.New("此容器的读取尚未迁移。")
	}
	var offset, limit uint32
	var requested []string
	switch sub {
	case 1:
		if args[0] != 1 || len(args) != 8 {
			return nil, invalid
		}
	case 4:
		if args[0] != 3 || len(args) != 18 || args[7] != 16 || args[12] != 16 {
			return nil, invalid
		}
		offset, limit = le.Uint32(args[8:]), le.Uint32(args[13:])
		if limit > 500 {
			return nil, invalid
		}
	case 5:
		if args[0] != 2 || len(args) < 11 || args[7] != 6 {
			return nil, invalid
		}
		n := int(le.Uint16(args[8:]))
		if len(args) != 11+16*n {
			return nil, invalid
		}
		for p := 10; p < len(args)-1; p += 16 {
			requested = append(requested, string(args[p:p+16]))
		}
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	if container == cardContainer {
		return s.cardStorageRead(tx, user, sub, offset, limit, requested)
	}
	if container == 5 {
		return s.keepnetRead(tx, user, sub, offset, limit, requested)
	}
	b, err := s.backpackResponse(tx, user, sub, offset, limit, requested)
	if err != nil {
		return nil, err
	}
	return b, tx.Commit()
}

func (s *service) backpackResponse(tx *sql.Tx, user int64, sub byte, offset, limit uint32, requested []string) ([]byte, error) {
	items, err := s.backpackItems(tx, user)
	if err != nil {
		return nil, err
	}
	switch sub {
	case 1:
		b := bytes.Clone(s.catalog.backpack.Info)
		le.PutUint32(b[5:], uint32(len(items)))
		return b, nil
	case 4:
		start := min(uint64(len(items)), uint64(offset))
		end := min(uint64(len(items)), start+uint64(limit))
		b := le.AppendUint16([]byte{6}, uint16(end-start))
		for _, i := range items[start:end] {
			b = append(b, i.guid...)
		}
		return b, nil
	}
	if len(requested) > 0 {
		byGUID := map[string]packItem{}
		for _, i := range items {
			byGUID[i.guid] = i
		}
		items = nil
		for _, g := range requested {
			if i, ok := byGUID[g]; ok {
				items = append(items, i)
			}
		}
	}
	if len(items) > math.MaxUint16 {
		return nil, errors.New("请分批读取背包详情。")
	}
	equipped, err := s.equippedSlots(tx, user)
	if err != nil {
		return nil, err
	}
	rods, err := savedRods(tx, user, false)
	if err != nil {
		return nil, err
	}
	parents := rigParents(rods)
	b := le.AppendUint16([]byte{3, 2, '6', '1'}, uint16(len(items)))
	for _, i := range items {
		element, err := s.inventoryElement(tx, user, i, equipped, false)
		if err != nil {
			return nil, err
		}
		element = rigParentElement(element, i, parents[i.guid], rods, false)
		if len(b)+len(element) > 8*1024*1024-18 {
			return nil, errors.New("请分批读取背包详情。")
		}
		b = append(b, element...)
	}
	return b, nil
}

//go:embed shop_factory.json.gz
var shopFactory []byte

func decodeGzipJSON(data []byte, target any) error {
	r, err := gzip.NewReader(bytes.NewReader(data))
	if err != nil {
		return err
	}
	defer r.Close()
	return json.NewDecoder(r).Decode(target)
}

var loadBackpackAssets = sync.OnceValues(func() (backpackCatalog, error) {
	var a backpackCatalog
	if err := json.Unmarshal(backpackData, &a); err != nil {
		return a, err
	}
	if err := decodeGzipJSON(shopFactory, &a.Factory); err != nil {
		return a, err
	}
	craft, err := loadCraftAssets()
	for id, t := range craft.Specimens {
		a.Factory[id] = t
	}
	return a, err
})

func (a *backpackCatalog) load() error {
	assets, err := loadBackpackAssets()
	*a = assets
	return err
}
