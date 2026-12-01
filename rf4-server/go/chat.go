package main

import (
	"bytes"
	"crypto/rand"
	"crypto/subtle"
	"database/sql"
	"encoding/hex"
	"errors"
	"regexp"
	"sort"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

const chatSchema = `CREATE TABLE IF NOT EXISTS chat_rooms(id TEXT PRIMARY KEY,region TEXT NOT NULL,name TEXT NOT NULL COLLATE NOCASE,
    owner INTEGER NOT NULL,salt BLOB,password_hash BLOB,UNIQUE(region,name));
    CREATE TABLE IF NOT EXISTS chat_room_members(userid INTEGER PRIMARY KEY,room TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS chat_members_by_room ON chat_room_members(room);
    CREATE TABLE IF NOT EXISTS chat_room_create_requests(userid INTEGER NOT NULL,request_id TEXT NOT NULL,room TEXT NOT NULL,
    PRIMARY KEY(userid,request_id));`

// Native operation results for personal channels.
const (
	roomNotFound      = 146
	badRoomPassword   = 147
	roomNameExists    = 154
	chatMaxCharacters = 512
)

// chatState is a connection's chat selection: the location channel it last
// joined on which water, and its personal channel.
type chatState struct {
	nav, place, region, channel string
}

func (c *rtConn) chatView() chatState {
	c.chatMu.Lock()
	defer c.chatMu.Unlock()
	return c.chat
}

func (c *rtConn) updateChat(f func(*chatState)) {
	c.chatMu.Lock()
	defer c.chatMu.Unlock()
	f(&c.chat)
}

func selectedChatUsers(db *sql.DB) map[int64]bool {
	out := map[int64]bool{}
	rows, err := db.Query("SELECT userid FROM chat_room_members")
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var u int64
		if rows.Scan(&u) == nil {
			out[u] = true
		}
	}
	return out
}

// onlineIDs are the accounts with an open realtime connection.
func (h *onlineHub) onlineIDs() map[int64]bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	out := map[int64]bool{}
	for _, u := range h.conns {
		out[u] = true
	}
	return out
}

// navCount is SessionHandlers.online_count(place, public_chat=True).
func (s *service) navCount(place string) uint32 {
	excluded := selectedChatUsers(s.accounts.db)
	n := map[int64]bool{}
	for u := range s.online.onlineIDs() {
		if !excluded[u] && s.currentPlace(u) == place {
			n[u] = true
		}
	}
	return uint32(len(n))
}

// navRoom is a location channel (DTO402) with the water's public occupancy.
func (s *service) navRoom(name, region, place string) []byte {
	display := []byte(name + "[" + region + "]")
	room := append(append(object(402), byte(len(display))), display...)
	room = append(append(room, byte(len(name))), name...)
	room = append(append(room, byte(len(region))), region...)
	room = append(room, make([]byte, 12)...)
	pos := 5
	for range 3 {
		pos += 1 + int(room[pos])
	}
	out := le.AppendUint32(bytes.Clone(room[:pos]), s.navCount(place))
	return append(out, room[pos+4:]...)
}

type chatRoomRow struct {
	id, region, name string
	owner            int64
	salt, hash       []byte
}

func readChatRoom(row interface{ Scan(...any) error }) (*chatRoomRow, error) {
	var r chatRoomRow
	err := row.Scan(&r.id, &r.region, &r.name, &r.owner, &r.salt, &r.hash)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	return &r, err
}

func (s *service) currentChatRoom(user int64) (*chatRoomRow, error) {
	return readChatRoom(s.accounts.db.QueryRow(`SELECT r.id,r.region,r.name,r.owner,r.salt,r.password_hash FROM chat_rooms r
        JOIN chat_room_members m ON r.id=m.room WHERE m.userid=?`, user))
}

func (s *service) roomMembers(room string) ([]int64, error) {
	rows, err := s.accounts.db.Query("SELECT userid FROM chat_room_members WHERE room=? ORDER BY userid", room)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []int64
	for rows.Next() {
		var u int64
		if err := rows.Scan(&u); err != nil {
			return nil, err
		}
		out = append(out, u)
	}
	return out, rows.Err()
}

func intsArray(v []int64) []byte {
	out := le.AppendUint16([]byte{5}, uint16(len(v)))
	for _, n := range v {
		out = le.AppendUint32(out, uint32(int32(n)))
	}
	return out
}

// personalRoom is chatrooms.room: a personal channel with its online members.
func (s *service) personalRoom(r *chatRoomRow, showMembers bool) ([]byte, error) {
	members, err := s.roomMembers(r.id)
	if err != nil {
		return nil, err
	}
	online := s.online.onlineIDs()
	var occupants []int64
	for _, u := range members {
		if online[u] {
			occupants = append(occupants, u)
		}
	}
	out := object(402)
	for _, v := range []string{r.id, r.name, r.region} {
		out = append(append(out, byte(len(v))), v...)
	}
	out = le.AppendUint32(out, uint32(len(occupants)))
	locked := byte(0)
	if r.salt != nil {
		locked = 1
	}
	out = append(out, 1, locked)
	if showMembers {
		out = append(out, intsArray(occupants)...)
	} else {
		out = append(out, 0)
	}
	out = le.AppendUint32(out, uint32(int32(r.owner)))
	return append(out, 0), nil
}

// chatRoom is handlers._chat_room for 24/1 and 24/3.
func (s *service) chatRoom(rt *rtConn, user int64, name, region string) ([]byte, error) {
	place := s.currentPlace(user)
	view := rt.chatView()
	rt.updateChat(func(c *chatState) {
		if c.place != place {
			c.nav, c.place = "", ""
		}
		if name != "" {
			c.nav, c.place, c.region = name, place, region
		}
	})
	room, err := s.currentChatRoom(user)
	if err != nil {
		return nil, err
	}
	rt.updateChat(func(c *chatState) {
		c.channel = ""
		if room != nil {
			c.channel = room.id
		}
	})
	if room != nil {
		return s.personalRoom(room, true)
	}
	view = rt.chatView()
	if view.nav == "" || view.place != place {
		return []byte{0}, nil
	}
	return s.navRoom(view.nav, view.region, place), nil
}

// chatMessage is chat.message: kind, str16 text, author, FILETIME and the
// (here empty) property array 135.
func chatMessage(kind byte, user int64, text string, now time.Time) []byte {
	out := append(object(401), kind)
	out = append(le.AppendUint16(out, uint16(len(text))), text...)
	out = le.AppendUint32(out, uint32(int32(user)))
	out = le.AppendUint64(out, uint64(int64((unixSeconds(now)+11644473600)*10_000_000)))
	return append(out, 3, 3, '1', '3', '5', 0, 0)
}

// chatPush is chat.push: the 24/27 request [message, channel, Int32 0].
func chatPush(message []byte, channel string) []byte {
	out := append([]byte{3, 3, '5', '2', '4', 3, 0}, message...)
	out = append(append(out, 0x14, byte(len(channel))), channel...)
	return append(out, 0x10, 0, 0, 0, 0, 1)
}

// parseChatText is chat.parse_text for the 24/10 text argument.
func parseChatText(args []byte) (string, bool) {
	if len(args) > 4096 || len(args) < 5 || args[0] != 1 || args[1] != 0 || args[2] != 0x14 && args[2] != 0x15 {
		return "", false
	}
	start, length, null := 4, int(args[3]), 255
	if args[2] == 0x15 {
		start, length, null = 5, int(le.Uint16(args[3:])), 65535
	}
	end := start + length
	if length == null || end > len(args) || !(bytes.Equal(args[end:], []byte{0}) || bytes.Equal(args[end:], []byte{1})) || !utf8.Valid(args[start:end]) {
		return "", false
	}
	text := strings.TrimSpace(string(args[start:end]))
	if text == "" || utf8.RuneCountInString(text) > chatMaxCharacters || strings.IndexFunc(text, unicode.IsControl) >= 0 {
		return "", false
	}
	return text, true
}

// sendChat handles 24/10: public chat reaches the players on this water
// outside personal channels; a personal channel reaches its members.
func (s *service) sendChat(rt *rtConn, user int64, args []byte, now time.Time) error {
	var muted int64
	_ = s.accounts.db.QueryRow("SELECT muted_until FROM admin_restrictions WHERE userid=?", user).Scan(&muted)
	if muted == -1 || muted > now.Unix() {
		return errors.New("该账号处于禁言期。")
	}
	text, ok := parseChatText(args)
	if !ok {
		return nil
	}
	place := s.currentPlace(user)
	rt.updateChat(func(c *chatState) {
		if c.place != place {
			c.nav, c.place = "", ""
		}
	})
	room, err := s.currentChatRoom(user)
	if err != nil {
		return err
	}
	channel := ""
	if room != nil {
		channel = room.id
	}
	if rt.chatView().channel != channel {
		// Another session switched rooms; wait for this client's refresh.
		return nil
	}
	payload := chatPush(chatMessage(0, user, text, now), channel)
	if room != nil {
		members, err := s.roomMembers(room.id)
		if err != nil {
			return err
		}
		for _, u := range members {
			s.online.broadcastTo(func(c *rtConn, cu int64) bool { return cu == u }, 24, 27, payload)
		}
		return nil
	}
	private := selectedChatUsers(s.accounts.db)
	s.online.broadcastTo(func(c *rtConn, cu int64) bool {
		return c.chatView().channel == "" && !private[cu] && s.currentPlace(cu) == place
	}, 24, 27, payload)
	return nil
}

// broadcastTo pushes to every open connection the filter accepts.
func (h *onlineHub) broadcastTo(accept func(*rtConn, int64) bool, main, sub byte, payload []byte) int {
	h.mu.Lock()
	targets := map[*rtConn]int64{}
	for c, u := range h.conns {
		targets[c] = u
	}
	h.mu.Unlock()
	sent := 0
	for c, u := range targets {
		if accept(c, u) && c.push(main, sub, bytes.Clone(payload)) == nil {
			sent++
		}
	}
	return sent
}

// chatArgs is chatrooms.arguments: strings, Int32s and nulls.
func chatArgs(data []byte, count int) ([]*string, []int32, error) {
	invalid := errors.New("频道请求格式无效。")
	if len(data) > 2048 || len(data) < 2 || int(data[0]) != count || data[1] != 0 {
		return nil, nil, invalid
	}
	pos := 2
	strs := make([]*string, count)
	ints := make([]int32, count)
	for i := range count {
		if pos >= len(data) {
			return nil, nil, errors.New("频道请求不完整。")
		}
		marker := data[pos]
		pos++
		switch {
		case marker == 0:
			continue
		case (marker == 0x0d || marker == 0x10) && pos+4 <= len(data):
			ints[i] = int32(le.Uint32(data[pos:]))
			pos += 4
			continue
		case marker != 0x14 && marker != 0x15:
			return nil, nil, errors.New("频道参数类型无效。")
		}
		width := 1
		if marker == 0x15 {
			width = 2
		}
		if pos+width > len(data) {
			return nil, nil, errors.New("频道参数不完整。")
		}
		size := int(data[pos])
		if width == 2 {
			size = int(le.Uint16(data[pos:]))
		}
		pos += width
		if size == 1<<(8*width)-1 {
			continue
		}
		if pos+size > len(data) || !utf8.Valid(data[pos:pos+size]) {
			return nil, nil, errors.New("频道参数编码无效。")
		}
		v := string(data[pos : pos+size])
		strs[i] = &v
		pos += size
	}
	if rest := data[pos:]; !bytes.Equal(rest, []byte{0}) && !bytes.Equal(rest, []byte{1}) {
		return nil, nil, errors.New("频道请求结尾无效。")
	}
	return strs, ints, nil
}

func chatString(v *string, optional bool) (string, error) {
	if optional && v == nil {
		return "", nil
	}
	if v == nil || len(*v) > 254 || strings.IndexFunc(*v, unicode.IsControl) >= 0 || !optional && strings.TrimSpace(*v) == "" {
		return "", errors.New("频道参数无效或过长。")
	}
	return *v, nil
}

var regionPattern = regexp.MustCompile(`^[A-Z0-9_-]{1,16}$`)

func passwordMatches(r *chatRoomRow, password string) bool {
	if r.salt == nil {
		return password == ""
	}
	return subtle.ConstantTimeCompare(r.hash, scryptKey([]byte(password), r.salt, 16384, 8, 1)) == 1
}

// personalChannel handles 24/2, 24/4, 24/5, 24/6, 24/7 and 24/9
// (rf4server.chatrooms.reply).
func (s *service) personalChannel(rt *rtConn, user int64, sub byte, args []byte, now time.Time) ([]byte, error) {
	db := s.accounts.db
	switch sub {
	case 6:
		strs, _, err := chatArgs(args, 3)
		if err != nil {
			return nil, err
		}
		region, err := chatString(strs[2], false)
		if err != nil {
			return nil, err
		}
		region = strings.ToUpper(region)
		name, err := chatString(strs[0], false)
		if err != nil {
			return nil, err
		}
		password, err := chatString(strs[1], true)
		if err != nil {
			return nil, err
		}
		if !regionPattern.MatchString(region) {
			return nil, errors.New("频道地区无效。")
		}
		name = strings.TrimSpace(name)
		var premium int64
		_ = db.QueryRow("SELECT premium_until FROM xp_entitlements WHERE userid=?", user).Scan(&premium)
		if premium <= now.Unix() {
			return nil, errors.New("创建个人频道需要有效的高级账号。")
		}
		var exists int
		if err = db.QueryRow("SELECT count(*) FROM chat_rooms WHERE region=? AND name=?", region, name).Scan(&exists); err != nil {
			return nil, err
		}
		if exists > 0 {
			return nil, opError{roomNameExists}
		}
		id := hex.EncodeToString(randomBytes(16))
		var salt, hash any
		if password != "" {
			b := make([]byte, 16)
			_, _ = rand.Read(b)
			salt, hash = b, scryptKey([]byte(password), b, 16384, 8, 1)
		}
		tx, err := db.Begin()
		if err != nil {
			return nil, err
		}
		defer tx.Rollback()
		if _, err = tx.Exec("INSERT INTO chat_rooms VALUES(?,?,?,?,?,?)", id, region, name, user, salt, hash); err != nil {
			return nil, err
		}
		if _, err = tx.Exec("INSERT INTO chat_room_members(userid,room) VALUES(?,?) ON CONFLICT(userid) DO UPDATE SET room=excluded.room", user, id); err != nil {
			return nil, err
		}
		if err = tx.Commit(); err != nil {
			return nil, err
		}
		rt.updateChat(func(c *chatState) { c.channel = id })
		room, err := s.currentChatRoom(user)
		if err != nil {
			return nil, err
		}
		return s.personalRoom(room, true)
	case 7:
		strs, _, err := chatArgs(args, 2)
		if err != nil {
			return nil, err
		}
		id, err := chatString(strs[0], false)
		if err != nil {
			return nil, err
		}
		password, err := chatString(strs[1], true)
		if err != nil {
			return nil, err
		}
		room, err := readChatRoom(db.QueryRow("SELECT id,region,name,owner,salt,password_hash FROM chat_rooms WHERE id=?", id))
		if err != nil {
			return nil, err
		}
		if room == nil {
			return nil, opError{roomNotFound}
		}
		if room.salt != nil && room.owner != user && !passwordMatches(room, password) {
			return nil, opError{badRoomPassword}
		}
		if _, err = db.Exec("INSERT INTO chat_room_members(userid,room) VALUES(?,?) ON CONFLICT(userid) DO UPDATE SET room=excluded.room", user, id); err != nil {
			return nil, err
		}
		rt.updateChat(func(c *chatState) { c.channel = id })
		return s.personalRoom(room, true)
	case 9:
		strs, _, err := chatArgs(args, 1)
		if err != nil {
			return nil, err
		}
		id, err := chatString(strs[0], false)
		if err != nil {
			return nil, err
		}
		var owner int64
		switch err = db.QueryRow("SELECT owner FROM chat_rooms WHERE id=?", id).Scan(&owner); {
		case errors.Is(err, sql.ErrNoRows):
		case err != nil:
			return nil, err
		case owner != user:
			return nil, errors.New("只有创建者可以删除频道。")
		default:
			if _, err = db.Exec("DELETE FROM chat_room_members WHERE room=?", id); err != nil {
				return nil, err
			}
			if _, err = db.Exec("DELETE FROM chat_rooms WHERE id=?", id); err != nil {
				return nil, err
			}
		}
		rt.updateChat(func(c *chatState) {
			if c.channel == id {
				c.channel = ""
			}
		})
		return []byte{0x0e}, nil
	case 4:
		strs, ints, err := chatArgs(args, 2)
		if err != nil {
			return nil, err
		}
		id, err := chatString(strs[1], false)
		if err != nil {
			return nil, err
		}
		online := s.online.onlineIDs()
		var users []int64
		switch ints[0] {
		case 1:
			room, err := s.currentChatRoom(user)
			if err != nil {
				return nil, err
			}
			if room == nil || room.id != id {
				return nil, errors.New("请先加入该频道。")
			}
			members, err := s.roomMembers(id)
			if err != nil {
				return nil, err
			}
			for _, u := range members {
				if online[u] {
					users = append(users, u)
				}
			}
		case 0:
			private := selectedChatUsers(db)
			place := s.currentPlace(user)
			for u := range online {
				if !private[u] && s.currentPlace(u) == place {
					users = append(users, u)
				}
			}
			sort.Slice(users, func(i, j int) bool { return users[i] < users[j] })
		default:
			return nil, errors.New("频道类型无效。")
		}
		return intsArray(users), nil
	case 2:
		strs, _, err := chatArgs(args, 2)
		if err != nil {
			return nil, err
		}
		name, err := chatString(strs[0], false)
		if err != nil {
			return nil, err
		}
		region, err := chatString(strs[1], false)
		if err != nil {
			return nil, err
		}
		if len(name)+len(region)+2 > 254 {
			return nil, errors.New("频道名称过长。")
		}
		if _, err = db.Exec("DELETE FROM chat_room_members WHERE userid=?", user); err != nil {
			return nil, err
		}
		rt.updateChat(func(c *chatState) { c.channel = "" })
		return s.chatRoom(rt, user, name, region)
	case 5:
		strs, _, err := chatArgs(args, 2)
		if err != nil {
			return nil, err
		}
		query, err := chatString(strs[0], true)
		if err != nil {
			return nil, err
		}
		nav, err := chatString(strs[1], true)
		if err != nil {
			return nil, err
		}
		query = strings.TrimSpace(query)
		var rooms [][]byte
		if nav != "" && len(nav) <= 250 && (query == "" || strings.Contains(strings.ToLower(nav), strings.ToLower(query))) {
			rooms = append(rooms, s.navRoom(nav, "CN", s.currentPlace(user)))
		}
		rows, err := db.Query("SELECT id,region,name,owner,salt,password_hash FROM chat_rooms WHERE instr(lower(name),lower(?))>0 ORDER BY name,region LIMIT 500", query)
		if err != nil {
			return nil, err
		}
		var list []*chatRoomRow
		for rows.Next() {
			r, err := readChatRoom(rows)
			if err != nil {
				rows.Close()
				return nil, err
			}
			list = append(list, r)
		}
		rows.Close()
		for _, r := range list {
			room, err := s.personalRoom(r, false)
			if err != nil {
				return nil, err
			}
			rooms = append(rooms, room)
		}
		out := le.AppendUint16([]byte{3, 3, '1', '3', '7'}, uint16(len(rooms)))
		for _, r := range rooms {
			out = append(out, r...)
		}
		return out, nil
	}
	return nil, errors.New("未知频道请求。")
}
