package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"
	"time"
)

func TestWeeklyParity(t *testing.T) {
	c, e := loadWeekly()
	if e != nil {
		t.Fatal(e)
	}
	b, e := os.ReadFile("testdata/weekly.json")
	if e != nil {
		t.Fatal(e)
	}
	var ref map[string][][]string
	if e = json.Unmarshal(b, &ref); e != nil {
		t.Fatal(e)
	}
	for date, expected := range ref {
		day, _ := time.ParseInLocation("2006-01-02", date, beijing)
		p := generatePlate(day, c)
		if len(p.Rows) != len(expected) {
			t.Fatal(date, len(p.Rows))
		}
		for i, r := range p.Rows {
			for j, x := range []string{r.Fish, r.Baits, r.Flavours, r.Lures, r.Star} {
				if x != expected[i][j] {
					t.Fatalf("%s %d %s field %d: %s != %s", date, i, r.Fish, j, x, expected[i][j])
				}
			}
		}
	}
}
func TestAdminEdits(t *testing.T) {
	s := testService(t)
	id, e := s.accounts.register("player", "渔友", "hash")
	if e != nil {
		t.Fatal(e)
	}
	cat, _ := loadWeekly()
	api := adminAPI{s.accounts.db, "local-test", cat}
	call := func(method, path, token string, data any) *httptest.ResponseRecorder {
		b, _ := json.Marshal(data)
		q := httptest.NewRequest(method, path, bytes.NewReader(b))
		q.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		api.ServeHTTP(w, q)
		return w
	}
	p := "/admin/player?id=1000001"
	if call("GET", p, "", nil).Code != 401 {
		t.Fatal("missing credentials accepted")
	}
	var a adminRecord
	w := call("GET", p, api.token, nil)
	if err := json.Unmarshal(w.Body.Bytes(), &a); err != nil {
		t.Fatal(err)
	}
	if a.ID != id || a.Level != 1 || a.XP != 0 || a.SilverCents != 5000 || a.GoldCents != 0 {
		t.Fatal(a)
	}
	for _, x := range a.Skills {
		if x != 0 {
			t.Fatal(x)
		}
	}
	edit := adminChange{a.ID, &a.Level, &a.SilverCents, &a.GoldCents, a.Skills[:], a.Revision}
	a.Level = 42
	a.SilverCents = 12345
	a.GoldCents = 678
	a.Skills[2] = 102.5
	w = call("PUT", p, api.token, edit)
	if w.Code != http.StatusOK {
		t.Fatal(w.Code, w.Body.String())
	}
	if call("PUT", p, api.token, edit).Code != 409 {
		t.Fatal("stale write")
	}
	w = call("GET", p, api.token, nil)
	var got adminRecord
	json.Unmarshal(w.Body.Bytes(), &got)
	if got.Level != 42 || got.XP != levelXP[41] || got.SilverCents != 12345 || got.GoldCents != 678 || got.Skills[2] != 102.5 {
		t.Fatal(got)
	}
	edit.Revision = got.Revision
	a.Level = 60
	a.Skills[0] = 201
	if call("PUT", p, api.token, edit).Code != 400 {
		t.Fatal("invalid skill accepted")
	}
	if string(call("GET", p, api.token, nil).Body.Bytes()) != w.Body.String() {
		t.Fatal("partial update")
	}
}
