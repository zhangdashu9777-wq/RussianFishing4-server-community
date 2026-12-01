package main

import (
	"bytes"
	"crypto/sha1"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

var le = binary.LittleEndian
var originalHashes = [9]string{
	"662ea7cba05450b6da0fee1e1f4bf92237843730", "60079f48100e3f6aa1315c3943e3682c4be69507",
	"4db62e4a468881950bf182bcc049e13072c4b73c", "de676d719ae70bb619b050094b7ac10ee7c51bd4",
	"7b30b5295d285b92a0e1ff6db8b631afc64c37b0", "f97cf4bbe7baa002293c9e6e5c20c691fc1a3ec1",
	"d00aece675c34614a4927a1cddbeb8d11d3a3704", "e21cbd4578e23b18a1172309c6a4b2be13d218c8",
	"5c64a1480e64d453c29e5d821468f8b8863098dd",
}

type blockSet struct {
	blocks [9][]byte
	hashes [9]string
}
type fileStamp struct {
	name        string
	size, mtime int64
}
type catalog struct {
	backpack       backpackCatalog
	scene          sceneAssets
	skills         skillCatalog
	dir            string
	bootstrap      []byte
	castTemplate   []byte
	heldTemplate   []byte
	cast           castCatalog
	qualifications []byte
	shops          shopCatalog
	market         fishMarket
	bites          biteData
	baits          baitData
	biteTemplate   *biteTemplate
	xp             xpData
	catchTemplate  []byte
	mu             sync.Mutex
	stamps         []fileStamp
	current        *blockSet
}

func loadCatalog(dir string) (*catalog, error) {
	c := &catalog{dir: filepath.Join(dir, "datablocks"), market: fishMarket{dir: dir}, bites: biteData{dir: dir}, baits: baitData{dir: dir}, xp: xpData{dir: dir}}
	for _, name := range []string{"full", "low"} {
		raw, err := os.ReadFile(filepath.Join(dir, "templates", name+".json"))
		if err != nil {
			return nil, err
		}
		var table struct {
			Templates map[string]struct{ Payload string }
		}
		if err = json.Unmarshal(raw, &table); err != nil {
			return nil, err
		}
		if row, ok := table.Templates["17/7"]; ok {
			c.heldTemplate, err = hex.DecodeString(row.Payload)
			if err != nil {
				return nil, err
			}
		}
		if row, ok := table.Templates["14/4"]; ok {
			c.catchTemplate, err = hex.DecodeString(row.Payload)
			if err != nil {
				return nil, err
			}
		}
		if row, ok := table.Templates["14/1"]; ok {
			c.castTemplate, err = hex.DecodeString(row.Payload)
			if err != nil {
				return nil, err
			}
		}
		if row, ok := table.Templates["5/1"]; ok {
			c.skills.template, err = hex.DecodeString(row.Payload)
			if err != nil {
				return nil, err
			}
		}
		if row, ok := table.Templates["1/1"]; ok {
			c.bootstrap, err = hex.DecodeString(row.Payload)
			if err != nil {
				return nil, err
			}
		}
	}
	if len(c.heldTemplate) != 45 || !bytes.HasPrefix(c.heldTemplate, object(158)) {
		return nil, errors.New("invalid 17/7 template")
	}
	if len(c.bootstrap) == 0 {
		return nil, errors.New("missing 1/1 bootstrap template")
	}
	if err := c.skills.initialize(); err != nil {
		return nil, err
	}
	if err := c.backpack.load(); err != nil {
		return nil, err
	}
	if err := c.scene.load(); err != nil {
		return nil, err
	}
	if len(c.castTemplate) != 45 || !bytes.Equal(c.castTemplate[:5], []byte{1, 158, 0, 0, 0}) {
		return nil, errors.New("invalid 14/1 cast template")
	}
	if err := c.cast.load(dir); err != nil {
		return nil, err
	}
	var err error
	if c.qualifications, err = loadQualifications(dir); err != nil {
		return nil, err
	}
	if c.biteTemplate, err = loadBiteTemplate(dir); err != nil {
		return nil, err
	}
	// DTO801 with one detailed catch: 813 at 17, its fish DTO25 at 86..222.
	if len(c.catchTemplate) != 763 || !bytes.HasPrefix(c.catchTemplate, object(801)) || !bytes.Equal(c.catchTemplate[86:91], object(25)) {
		return nil, errors.New("invalid 14/4 catch template")
	}
	return c, nil
}

func (c *catalog) snapshot() *blockSet {
	c.mu.Lock()
	defer c.mu.Unlock()
	var stamps []fileStamp
	paths := []string{"hashes.json"}
	for i := 1; i <= 9; i++ {
		base := "block" + strconv.Itoa(i)
		paths = append(paths, base+".bin", base+"_orig.bin")
	}
	for _, name := range paths {
		if fi, err := os.Stat(filepath.Join(c.dir, name)); err == nil {
			stamps = append(stamps, fileStamp{name, fi.Size(), fi.ModTime().UnixNano()})
		}
	}
	if c.current != nil && slices.Equal(c.stamps, stamps) {
		return c.current
	}
	set := blockSet{hashes: originalHashes}
	var meta struct {
		Hashes []string
		Index  int
		Blocks map[string]json.RawMessage
	}
	raw, _ := os.ReadFile(filepath.Join(c.dir, "hashes.json"))
	valid := json.Unmarshal(raw, &meta) == nil && len(meta.Hashes) == 9
	for _, h := range meta.Hashes {
		_, err := hex.DecodeString(h)
		if len(h) != 40 || err != nil || h != strings.ToLower(h) {
			valid = false
			break
		}
	}
	for i := 1; i <= 9; i++ {
		base := "block" + strconv.Itoa(i)
		_, declared := meta.Blocks[strconv.Itoa(i)]
		if valid && (declared || meta.Index == i) && (i <= 3 || i == 5 || i == 6) {
			if b := c.verified(base+".bin", meta.Hashes[i-1]); b != nil {
				set.blocks[i-1] = b
				set.hashes[i-1] = meta.Hashes[i-1]
				continue
			}
		}
		set.blocks[i-1] = c.verified(base+"_orig.bin", originalHashes[i-1])
	}
	c.stamps, c.current = stamps, &set
	return &set
}

func (c *catalog) verified(name, digest string) []byte {
	b, err := os.ReadFile(filepath.Join(c.dir, name))
	if err != nil {
		return nil
	}
	hash := sha1.Sum(b)
	if hex.EncodeToString(hash[:]) != digest {
		return nil
	}
	return b
}

func sized(b []byte) []byte { return append(le.AppendUint32(nil, uint32(len(b))), b...) }
func (c *catalog) call(main, sub byte, args []byte) ([]byte, error) {
	args = bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'})
	switch [2]byte{main, sub} {
	case [2]byte{1, 1}:
		return c.bootstrap, nil
	case [2]byte{1, 2}:
		now := time.Now()
		ticks := (now.Unix()+11644473600)*10000000 + int64(now.Nanosecond()/100)
		return le.AppendUint64([]byte{0x11}, uint64(ticks)), nil
	case [2]byte{1, 10}:
		if len(args) < 4 || args[0] != 1 || args[2] != 0x14 || args[3] == 0 || int(args[3])+4 > len(args) {
			return nil, errors.New("地图元数据请求无效。")
		}
		name := strings.ToValidUTF8(string(args[4:4+int(args[3])]), "\uFFFD")
		out := le.AppendUint32([]byte{1}, 15003)
		out = append(out, sized([]byte(name))...)
		return append(out, 0), nil
	case [2]byte{1, 4}:
		if (len(args) != 7 && len(args) != 8) || args[0] != 1 || args[1] != 0 || (args[2] != 0x10 && args[2] != 0x0d) || (len(args) == 8 && args[7] != 0) {
			return nil, errors.New("登录数据块请求参数无效。")
		}
		index := int64(le.Uint32(args[3:]))
		if args[2] == 0x0d {
			index = int64(int32(index))
		}
		set := c.snapshot()
		if index < 1 || index > 9 || set.blocks[index-1] == nil {
			return nil, fmt.Errorf("登录数据块 %d 不可用，请联系管理员检查服务端更新。", index)
		}
		return append([]byte{8}, sized(set.blocks[index-1])...), nil
	case [2]byte{1, 5}:
		out := []byte{4, 9, 0}
		for _, h := range c.snapshot().hashes {
			out = append(out, sized([]byte(h))...)
		}
		return out, nil
	case [2]byte{3, 30}, [2]byte{3, 31}:
		return []byte{1, 32, 3, 0, 0, 0, 0, 0}, nil
	case [2]byte{3, 40}:
		// A success DTO would also route into native inventory; the award
		// container is not established, so nothing is acknowledged.
		return nil, errors.New("奖项显示设置暂未支持。")
	case [2]byte{17, 8}, [2]byte{3, 8}, [2]byte{3, 10}, [2]byte{1, 15}, [2]byte{1, 18}:
		return []byte{14}, nil
	case [2]byte{22, 6}:
		// Shop clock sync: the client waits for a Boolean (always true) and
		// drops the connection after about 35 s without one.
		return []byte{14}, nil
	case [2]byte{19, 6}:
		return []byte{6, 0, 0}, nil // no GUIDs
	case [2]byte{24, 12}:
		return []byte{5, 0, 0}, nil
	case [2]byte{21, 5}:
		return []byte{3, 3, '1', '4', '5', 0, 0}, nil // empty workshop array
	case [2]byte{3, 41}:
		return []byte{3, 2, '6', '1', 0, 0}, nil // no items
	case [2]byte{9, 5}:
		return []byte{3, 2, '9', '7', 0, 0}, nil
	case [2]byte{23, 1}:
		return nil, errors.New("premium store catalog is unavailable in this source snapshot")
	case [2]byte{28, 1}:
		if len(args) != 0 && !bytes.Equal(args, []byte{0, 0, 0}) && !bytes.Equal(args, []byte{0, 0, 1}) {
			return nil, errors.New("资格任务请求参数无效。")
		}
		return c.qualifications, nil
	}
	return nil, fmt.Errorf("Go 服务端尚未实现 %d/%d。", main, sub)
}
