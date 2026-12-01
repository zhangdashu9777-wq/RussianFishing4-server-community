package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
)

// Native rod enums from the item definition dump (playerrecords
// casting_equipment_types): the byte at definition offset 164 of a class 3 item.
type rodTypes struct {
	once  sync.Once
	types map[string]int
}

var rodTypeTable rodTypes

func (r *rodTypes) load(dir string) {
	r.types = map[string]int{}
	var defs map[string][]int64
	var full struct {
		Items []struct {
			I   int64
			Ext []string
		}
	}
	raw, err := os.ReadFile(filepath.Join(dir, "item_defs.json"))
	if err != nil || json.Unmarshal(raw, &defs) != nil {
		return
	}
	raw, err = os.ReadFile(filepath.Join(dir, "item_defs_full.json"))
	if err != nil || json.Unmarshal(raw, &full) != nil {
		return
	}
	ext := map[int64][]string{}
	for _, d := range full.Items {
		ext[d.I] = d.Ext
	}
	const index, shift = (164 - 96) / 8, 8 * ((164 - 96) % 8)
	for sid, d := range defs {
		if len(d) < 2 || d[1] != 3 {
			continue
		}
		words := ext[d[0]]
		if len(words) <= index {
			r.types[sid] = 0
			continue
		}
		v, err := strconv.ParseUint(strings.TrimPrefix(words[index], "0x"), 16, 64)
		if err == nil {
			r.types[sid] = int(v>>shift) & 255
		}
	}
}

// rodType returns the rod's native type enum, or ok=false for a non-rod.
func rodType(dir, sid string) (int, bool) {
	rodTypeTable.once.Do(func() { rodTypeTable.load(dir) })
	v, ok := rodTypeTable.types[sid]
	return v, ok
}
