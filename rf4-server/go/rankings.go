package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"time"
	"unicode/utf8"
)

func loadQualifications(data string) ([]byte, error) {
	raw, err := os.ReadFile(filepath.Join(data, "qualification_defs.json"))
	if err != nil {
		return nil, err
	}
	var q struct {
		Data   string `json:"wire_catalogue_hex"`
		Source struct {
			Digest string `json:"wire_catalogue_sha256"`
		}
		Qualifications []struct{ ID int }
	}
	if err = json.Unmarshal(raw, &q); err != nil {
		return nil, err
	}
	b, err := hex.DecodeString(q.Data)
	ids := [9]bool{}
	for _, entry := range q.Qualifications {
		if entry.ID < 1 || entry.ID > 8 {
			return nil, errors.New("invalid qualification id")
		}
		ids[entry.ID] = true
	}
	for _, found := range ids[1:] {
		if !found {
			return nil, errors.New("incomplete qualifications")
		}
	}
	if err != nil || !bytes.HasPrefix(b, []byte{1, 0x93, 0x13, 0, 0, 0}) || fmt.Sprintf("%x", sha256.Sum256(b)) != q.Source.Digest {
		return nil, errors.New("invalid qualification catalogue")
	}
	return b, nil
}

func (s *service) call(user int64, main, sub byte, args []byte) ([]byte, error) {
	if main == 4 && (sub == 1 || sub == 4 || sub == 5) {
		return s.storageCall(user, sub, bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'}))
	}
	if main == 5 && (sub == 1 || sub == 2 || sub == 4) {
		return s.skillTree(user, sub, bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'}))
	}
	if main == 24 && sub == 22 {
		return s.lastPlay(user, bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'}))
	}
	if main == 14 && sub == 4 {
		return s.emptyRetrieve(user)
	}
	if main == 14 && sub == 6 {
		return s.releaseFish(user, bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'}))
	}
	if main == 14 && sub == 5 {
		return s.keepFish(user, bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'}))
	}
	if main == 14 && sub == 1 {
		payload, err := s.castParameters(user, bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'}))
		if err != nil {
			return nil, errors.New("抛竿准备失败，请检查钓组存档。")
		}
		return payload, nil
	}
	if main == 20 && sub == 1 {
		return s.marketQuote(user, bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'}))
	}
	if main == 24 && sub == 21 {
		return s.recordBoard(bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'}), time.Now())
	}
	if main == 27 && sub >= 1 && sub <= 4 {
		b, err := s.cardAction(user, sub, bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'}))
		if errors.Is(err, errCardAction) {
			log.Printf("卡牌操作被拒绝 27/%d userid=%d", sub, user)
		}
		return b, err
	}
	if main == 28 && sub == 2 {
		body := bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'})
		if len(body) != 0 && !bytes.Equal(body, []byte{0, 0, 0}) && !bytes.Equal(body, []byte{0, 0, 1}) {
			return nil, errors.New("资格任务请求参数无效。")
		}
		tx, err := s.accounts.db.Begin()
		if err != nil {
			return nil, err
		}
		defer tx.Rollback()
		return s.qualificationProgress(tx, user, nil)
	}
	if main == 24 && sub == 20 {
		return s.playerRanking(bytes.TrimPrefix(args, []byte{3, 3, '5', '2', '4'}))
	}
	return s.catalog.call(main, sub, args)
}

func (s *service) playerRanking(args []byte) ([]byte, error) {
	invalid := errors.New("排行榜请求参数无效。")
	if len(args) < 10 || args[0] != 2 || args[1] != 0 || args[2] != 0x14 {
		return nil, invalid
	}
	n := int(args[3])
	if n == 0 || len(args) != 10+n || args[4+n] != 0x0d || args[len(args)-1] != 0 {
		return nil, invalid
	}
	name := strings.ToValidUTF8(string(args[4:4+n]), "\uFFFD")
	if utf8.RuneCountInString(name) > 128 {
		return nil, invalid
	}
	region := le.Uint32(args[5+n:])
	if region > 255 {
		return nil, invalid
	}
	type player struct {
		ID       int64  `json:"id"`
		Name     string `json:"name"`
		Avatar   string `json:"avatar"`
		Level    int64  `json:"level"`
		GameTime int    `json:"game_time"`
	}
	users := []player{}
	if name == "most_exp" && region == 0 {
		rows, err := s.accounts.db.Query("SELECT userid,name,level FROM accounts WHERE userid IS NOT NULL ORDER BY level DESC,exp DESC,userid ASC LIMIT 100")
		if err != nil {
			return nil, errors.New("排行榜读取失败。")
		}
		defer rows.Close()
		for rows.Next() {
			var p player
			if err = rows.Scan(&p.ID, &p.Name, &p.Level); err != nil {
				return nil, errors.New("排行榜读取失败。")
			}
			users = append(users, p)
		}
		if rows.Err() != nil {
			return nil, errors.New("排行榜读取失败。")
		}
	}
	b, err := json.Marshal(struct {
		Success  bool     `json:"success"`
		ID       string   `json:"id"`
		Region   string   `json:"region"`
		Modified int64    `json:"modified"`
		Users    []player `json:"users"`
	}{true, name, "GL", time.Now().Unix(), users})
	if err != nil {
		return nil, err
	}
	return append([]byte{8}, sized(b)...), nil
}
