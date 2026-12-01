package main

import (
	_ "embed"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

//go:embed record_boards.json
var recordBoardData []byte

type boardAssets struct {
	Rods    map[string][]string
	Places  map[string][2]string
	Aliases map[string]string
}

var loadBoardAssets = sync.OnceValues(func() (boardAssets, error) {
	var assets boardAssets
	err := json.Unmarshal(recordBoardData, &assets)
	return assets, err
})

type boardRequest struct {
	id, kind, locale string
	region           uint32
}

func parseBoard(args []byte) (boardRequest, error) {
	invalid := errors.New("排行榜请求参数无效。")
	var q boardRequest
	if len(args) < 3 || args[0] != 4 || args[1] != 0 {
		return q, invalid
	}
	b := args[2:]
	for i, field := range []*string{&q.id, &q.kind, &q.locale} {
		if i == 1 {
			if len(b) < 5 || b[0] != 13 {
				return q, invalid
			}
			q.region = le.Uint32(b[1:])
			b = b[5:]
			if q.region > 255 {
				return q, invalid
			}
		}
		if len(b) < 2 || b[0] != 20 {
			return q, invalid
		}
		n := int(b[1])
		if n == 0 || n == 255 || len(b) < 2+n {
			return q, invalid
		}
		raw := b[2 : 2+n]
		b = b[2+n:]
		limit := 16
		if i == 0 {
			limit = 128
		}
		if !utf8.Valid(raw) || utf8.RuneCount(raw) > limit {
			return q, invalid
		}
		*field = string(raw)
	}
	if len(b) != 1 || b[0] != 0 {
		return q, invalid
	}
	return q, nil
}

type recordGroup struct {
	Fish    map[string]string `json:"fish"`
	Records []map[string]any  `json:"records"`
}

func (s *service) recordBoard(args []byte, now time.Time) ([]byte, error) {
	q, err := parseBoard(args)
	if err != nil {
		return nil, err
	}
	assets, err := loadBoardAssets()
	if err != nil {
		return nil, err
	}
	groups := []recordGroup{}
	_, place := assets.Places[q.id]
	rods, classified := assets.Rods[q.kind]
	if q.region == 0 && (q.kind == "DEF" || classified) && (q.id == "absolute" || q.id == "weekly" || place) {
		groups, err = s.fishStandings(q, assets, rods, now)
		if err != nil {
			return nil, err
		}
	}
	raw, err := json.Marshal(map[string]any{"success": true, "id": q.id, "type": q.kind, "locale": q.locale, "region": "GL", "modified": now.Unix(), "records": groups})
	if err != nil {
		return nil, err
	}
	return append([]byte{8}, sized(raw)...), nil
}

func (s *service) fishStandings(q boardRequest, assets boardAssets, rods []string, now time.Time) ([]recordGroup, error) {
	prices, err := s.catalog.market.load()
	if err != nil {
		return nil, err
	}
	filter := ""
	var params []any
	switch q.id {
	case "absolute":
	case "weekly":
		utc := now.UTC()
		day := utc.Truncate(24 * time.Hour)
		monday := day.AddDate(0, 0, -(int(utc.Weekday())+6)%7)
		filter += " AND c.awarded_at BETWEEN ? AND ?"
		params = append(params, monday.Unix(), now.Unix())
	default:
		filter += " AND c.place=?"
		params = append(params, q.id)
	}
	if rods != nil {
		encoded, err := json.Marshal(rods)
		if err != nil {
			return nil, err
		}
		filter += ` AND CASE WHEN json_type(details,'$.equipment_ids') IS NOT NULL THEN
            CASE WHEN json_type(details,'$.equipment_ids')='array' AND json_array_length(details,'$.equipment_ids')=1 THEN json_extract(details,'$.equipment_ids[0]') END
            WHEN json_type(details,'$.equipment')='object' AND (SELECT count(*) FROM json_each(details,'$.equipment'))=1 THEN
            (SELECT key FROM json_each(details,'$.equipment')) END IN (SELECT value FROM json_each(?))`
		params = append(params, string(encoded))
	}
	// Keep one entry per player before selecting the five leaders per species.
	// The public reset affects standings only. Badge counts use lifetime catches.
	rows, err := s.accounts.db.Query(`WITH ledger AS (
        SELECT rowid AS award_row,*,CASE WHEN json_valid(breakdown_json) THEN breakdown_json ELSE '{}' END AS details FROM catch_xp_awards
    ), eligible AS (
        SELECT c.userid,a.name,a.level,replace(c.species,'.','_') AS fish,c.guid,c.weight_g,c.xp,c.place,c.awarded_at,m.bait,
            row_number() OVER(PARTITION BY replace(c.species,'.','_'),c.userid ORDER BY c.weight_g DESC,c.awarded_at,c.guid) AS personal
        FROM ledger c JOIN accounts a ON c.userid=a.userid LEFT JOIN ranking_catches m ON c.userid=m.userid AND c.guid=m.guid
        WHERE c.weight_g>0 AND length(c.guid)=16 AND c.award_row>(SELECT after_rowid FROM record_epoch WHERE name='v1')`+filter+`
    ), ranked AS (
        SELECT *,row_number() OVER(PARTITION BY fish ORDER BY weight_g DESC,awarded_at,userid,guid) AS position FROM eligible WHERE personal=1
    ), grades AS (
        SELECT userid,guid,grade,1 AS priority FROM catch_history
        UNION ALL SELECT c.userid,c.guid,coalesce(nullif(m.fish_size,0),json_extract(c.details,'$.grade')),2 FROM ledger c
            LEFT JOIN ranking_catches m ON c.userid=m.userid AND c.guid=m.guid
        UNION ALL SELECT userid,guid,fish_size,3 FROM corf WHERE weight_g>0
        UNION ALL SELECT userid,guid,fish_size,4 FROM catch_pending WHERE weight_g>0
    ), unique_grades AS (
        SELECT userid,grade,row_number() OVER(PARTITION BY userid,guid ORDER BY priority) AS n FROM grades WHERE grade BETWEEN 1 AND 4
    ), trophies AS (SELECT userid,count(*) AS n FROM unique_grades WHERE n=1 AND grade IN (3,4) GROUP BY userid)
    SELECT fish,ranked.userid,name,level,weight_g,xp,coalesce(place,''),awarded_at,coalesce(bait,''),coalesce(trophies.n,0)
    FROM ranked LEFT JOIN trophies ON ranked.userid=trophies.userid WHERE position<=5 ORDER BY fish,position`, params...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	chinese := strings.HasPrefix(strings.ToLower(q.locale), "zh")
	groups := []recordGroup{}
	previous := ""
	for rows.Next() {
		var fish, name, place, bait string
		var user, level, weight, xp, date, trophies int64
		if err = rows.Scan(&fish, &user, &name, &level, &weight, &xp, &place, &date, &bait, &trophies); err != nil {
			return nil, err
		}
		if len(groups) == 0 || previous != fish {
			previous = fish
			wire := assets.Aliases[fish]
			if wire == "" {
				wire = fish
			}
			price, _ := prices.fishPrice(place, wire)
			label := price.NameEN
			if chinese {
				label = price.NameCN
			}
			if label == "" {
				label = fish
			}
			groups = append(groups, recordGroup{Fish: map[string]string{"id": wire, "name": label}})
		}
		names := assets.Places[place]
		location := names[0]
		if chinese {
			location = names[1]
		}
		if location == "" {
			location = place
		}
		i := len(groups) - 1
		groups[i].Records = append(groups[i].Records, map[string]any{
			"skin": nil, "weight": weight, "location": map[string]string{"id": place, "name": location},
			"bait_lure": map[string]string{"id": bait, "name": bait}, "date": date, "exp": min(max(0, xp), 1<<31-1),
			"user": map[string]any{"id": user, "name": name, "avatar": "", "level": level, "online": false, "pvp": 0, "trph": trophies, "role": 0, "qual": 0, "region": "GL"},
		})
	}
	return groups, rows.Err()
}
