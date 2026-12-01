package main

import (
	"errors"
	"testing"
	"time"
)

func TestPersonalChannelFlow(t *testing.T) {
	s := testService(t)
	owner, _ := s.accounts.register("owner", "owner", "hash")
	guest, _ := s.accounts.register("guest", "guest", "hash")
	if _, err := s.accounts.db.Exec("INSERT INTO xp_entitlements(userid,premium_until) VALUES(?,?)", owner, time.Now().Unix()+3600); err != nil {
		t.Fatal(err)
	}
	a, b := &rtConn{}, &rtConn{}
	s.online.add(a, owner)
	s.online.add(b, guest)
	str := func(v string) []byte { return append([]byte{0x14, byte(len(v))}, v...) }
	create := append(append(append([]byte{3, 0}, str("Bass")...), str("pw")...), append(str("cn"), 0)...)
	if _, err := s.personalChannel(a, owner, 6, create, time.Now()); err != nil {
		t.Fatal(err)
	}
	id := a.chatView().channel
	if len(id) != 32 {
		t.Fatalf("channel %q", id)
	}
	if _, err := s.personalChannel(a, owner, 6, create, time.Now()); !errors.Is(err, opError{roomNameExists}) {
		t.Fatalf("duplicate name: %v", err)
	}
	join := func(password string) error {
		_, err := s.personalChannel(b, guest, 7, append(append(append([]byte{2, 0}, str(id)...), str(password)...), 0), time.Now())
		return err
	}
	if err := join("nope"); !errors.Is(err, opError{badRoomPassword}) {
		t.Fatalf("wrong password: %v", err)
	}
	if err := join("pw"); err != nil || b.chatView().channel != id {
		t.Fatalf("join: %v", err)
	}
	if _, err := s.personalChannel(b, guest, 9, append(append([]byte{1, 0}, str(id)...), 0), time.Now()); err == nil {
		t.Fatal("guest deleted the room")
	}
	if out, err := s.personalChannel(a, owner, 9, append(append([]byte{1, 0}, str(id)...), 0), time.Now()); err != nil || string(out) != "\x0e" {
		t.Fatalf("delete: %v", err)
	}
	if room, _ := s.currentChatRoom(guest); room != nil {
		t.Fatal("members kept a deleted room")
	}
}
