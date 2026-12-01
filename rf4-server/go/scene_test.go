package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"os"
	"testing"
)

func TestMapWireAgainstReference(t *testing.T) {
	var a sceneAssets
	if err := a.load(); err != nil {
		t.Fatal(err)
	}
	b, err := os.ReadFile("testdata/scene_weather.json")
	if err != nil {
		t.Fatal(err)
	}
	var expected map[string]string
	if err = json.Unmarshal(b, &expected); err != nil {
		t.Fatal(err)
	}
	for name, digest := range expected {
		m := a.Maps[name]
		b := m.encode(name, &a.Rules, weatherAnchorDay)
		if fmt.Sprintf("%x", sha256.Sum256(b)) != digest {
			t.Errorf("weather mismatch: %s", name)
		}
	}
}
func TestSceneTransactionsAndIdentity(t *testing.T) {
	s := testService(t)
	id, err := s.accounts.register("scene", "小渔友", "hash")
	if err != nil {
		t.Fatal(err)
	}
	ss := sceneSession{restore: true}
	call := func(main, sub byte, name string) ([]byte, []serverPush, error) {
		return s.sceneCall(&ss, id, main, sub, append([]byte{1, 0, 20, byte(len(name))}, name...), weatherAnchor)
	}
	b, _, err := call(3, 1, "")
	if err != nil || le.Uint32(b[1:]) != 307 || le.Uint32(b[5:]) != uint32(id) || !bytes.Equal(b[10:10+len("小渔友")], []byte("小渔友")) {
		t.Fatal("profile", err)
	}
	b, _, err = call(1, 13, "")
	if err != nil || le.Uint32(b[1:]) != 206 || !bytes.Contains(b, []byte(homeLake)) {
		t.Fatal("current map", err)
	}
	const paid = "level_010_belaya"
	b, p, err := call(1, 14, paid)
	if err != nil || le.Uint32(b[1:]) != 98765 || len(p) != 1 || !bytes.Contains(b, []byte(paid)) || !bytes.Contains(b, []byte("小渔友")) {
		t.Fatal("paid entry", err)
	}
	_, p, err = call(1, 14, paid)
	if err != nil || len(p) != 0 {
		t.Fatal("charged twice", err)
	}
	_, err = s.accounts.db.Exec("UPDATE accounts SET money=0 WHERE userid=?", id)
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err = call(1, 14, "level_009_ahtuba"); err == nil {
		t.Fatal("unfunded transfer")
	}
	b, _, err = call(1, 17, homeLake)
	if err != nil || !bytes.Contains(b, []byte(paid)) {
		t.Fatal("restore after refused entry", err)
	}
}
