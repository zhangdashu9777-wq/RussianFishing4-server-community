package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"math"
	"math/big"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

type accountSummary struct {
	ID          int64
	Login, Name string
}
type adminRecord struct {
	accountSummary
	Level                      int
	XP, SilverCents, GoldCents int64
	Skills                     [11]float64
	Revision                   string
}
type adminChange struct {
	ID                     int64
	Level                  *int
	SilverCents, GoldCents *int64
	Skills                 []float64
	Revision               string
}
type adminAPI struct {
	db     *sql.DB
	token  string
	weekly *weekCatalog
}

func readPlayer(tx *sql.Tx, id int64) (adminRecord, error) {
	var a adminRecord
	err := tx.QueryRow("SELECT userid,coalesce(login_name,name),name,level,exp,money,gold FROM accounts WHERE userid=?", id).Scan(&a.ID, &a.Login, &a.Name, &a.Level, &a.XP, &a.SilverCents, &a.GoldCents)
	if err != nil {
		return a, err
	}
	rows, err := tx.Query("SELECT category,progress FROM skill_state WHERE userid=? AND category BETWEEN 1 AND 11", id)
	if err != nil {
		return a, err
	}
	defer rows.Close()
	for rows.Next() {
		var cat int
		var value float64
		if err = rows.Scan(&cat, &value); err != nil {
			return a, err
		}
		a.Skills[cat-1] = value
	}
	if err = rows.Err(); err != nil {
		return a, err
	}
	raw, err := json.Marshal(a)
	if err != nil {
		return a, err
	}
	a.Revision = fmt.Sprintf("%x", sha256.Sum256(raw))
	return a, nil
}
func (s *adminAPI) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), []byte("Bearer "+s.token)) != 1 {
		reject(w, 401, "管理凭据无效，请重新导入连接文件。")
		return
	}
	switch {
	case r.URL.Path == "/admin/weekly" && r.Method == "GET":
		day := time.Now()
		if q := r.URL.Query().Get("date"); q != "" {
			var err error
			day, err = time.ParseInLocation("2006-01-02", q, beijing)
			if err != nil {
				reject(w, 400, "日期无效")
				return
			}
		}
		jsonReply(w, 200, generatePlate(day, s.weekly))
	case r.URL.Path == "/admin/accounts" && r.Method == "GET":
		q := strings.TrimSpace(r.URL.Query().Get("q"))
		if len(q) > 256 {
			reject(w, 400, "搜索词过长")
			return
		}
		rows, err := s.db.Query(`SELECT userid,coalesce(login_name,name),name FROM accounts WHERE userid IS NOT NULL
    AND (?='' OR cast(userid AS TEXT)=? OR instr(lower(name),lower(?))>0 OR instr(lower(coalesce(login_name,'')),lower(?))>0)
    ORDER BY CASE WHEN cast(userid AS TEXT)=? OR login_name=? OR name=? THEN 0 ELSE 1 END,userid LIMIT 100`, q, q, q, q, q, q, q)
		if err != nil {
			reject(w, 503, "账号库读取失败")
			return
		}
		defer rows.Close()
		list := []accountSummary{}
		for rows.Next() {
			var a accountSummary
			if rows.Scan(&a.ID, &a.Login, &a.Name) != nil {
				reject(w, 503, "账号记录读取失败")
				return
			}
			list = append(list, a)
		}
		if rows.Err() != nil {
			reject(w, 503, "账号库读取失败")
			return
		}
		jsonReply(w, 200, list)
	case r.URL.Path == "/admin/player" && (r.Method == "GET" || r.Method == "PUT"):
		s.player(w, r)
	default:
		reject(w, 404, "未知操作")
	}
}
func (s *adminAPI) player(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(r.URL.Query().Get("id"), 10, 64)
	if err != nil || id <= 0 {
		reject(w, 400, "账号 ID 无效")
		return
	}
	var edit adminChange
	if r.Method == "PUT" {
		d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 8192))
		d.DisallowUnknownFields()
		if d.Decode(&edit) != nil || d.Decode(&struct{}{}) != io.EOF || edit.ID != id || edit.Level == nil || edit.SilverCents == nil || edit.GoldCents == nil || len(edit.Skills) != 11 || edit.Revision == "" {
			reject(w, 400, "账号数据不完整")
			return
		}
	}
	tx, err := s.db.BeginTx(r.Context(), nil)
	if err != nil {
		reject(w, 503, "账号库忙，请重试")
		return
	}
	defer tx.Rollback()
	a, err := readPlayer(tx, id)
	if errors.Is(err, sql.ErrNoRows) {
		reject(w, 404, "账号不存在")
		return
	}
	if err != nil {
		reject(w, 503, "读取账号失败")
		return
	}
	if r.Method == "GET" {
		jsonReply(w, 200, a)
		return
	}
	if edit.Revision != a.Revision {
		reject(w, 409, "账号数据已变化，请重新读取后再保存。")
		return
	}
	level, silver, gold := *edit.Level, *edit.SilverCents, *edit.GoldCents
	if (level != a.Level && (level < 1 || level > len(levelXP))) || silver < 0 || gold < 0 {
		reject(w, 400, "等级或余额超出范围")
		return
	}
	for i, x := range edit.Skills {
		if x != a.Skills[i] && (math.IsNaN(x) || math.IsInf(x, 0) || x < 0 || x > skillLimit[i]) {
			reject(w, 400, fmt.Sprintf("技能 %d 超出上限 %.0f%%", i+1, skillLimit[i]))
			return
		}
	}
	xp := a.XP
	if level != a.Level {
		xp = levelXP[level-1]
	}
	_, err = tx.Exec("UPDATE accounts SET level=?,exp=?,money=?,gold=? WHERE userid=?", level, xp, silver, gold, id)
	for i, pct := range edit.Skills {
		if err != nil {
			break
		}
		if pct != a.Skills[i] {
			_, err = tx.Exec("INSERT INTO skill_state(userid,category,progress) VALUES(?,?,?) ON CONFLICT(userid,category) DO UPDATE SET progress=excluded.progress", id, i+1, pct)
		}
	}
	if err == nil {
		a, err = readPlayer(tx, id)
	}
	if err == nil {
		err = tx.Commit()
	}
	if err != nil {
		reject(w, 503, "保存失败，请重新读取账号。")
		return
	}
	jsonReply(w, 200, a)
}

func adminCertificate(host string) (tls.Certificate, string, error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return tls.Certificate{}, "", err
	}
	serial, err := rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 128))
	if err != nil {
		return tls.Certificate{}, "", err
	}
	now := time.Now()
	leaf := x509.Certificate{SerialNumber: serial, Subject: pkix.Name{CommonName: "RF4 Account Manager"}, NotBefore: now.Add(-5 * time.Minute), NotAfter: now.AddDate(1, 0, 0), KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}}
	if ip := net.ParseIP(host); ip != nil {
		leaf.IPAddresses = []net.IP{ip}
	} else {
		leaf.DNSNames = []string{host}
	}
	der, err := x509.CreateCertificate(rand.Reader, &leaf, &leaf, &key.PublicKey, key)
	if err != nil {
		return tls.Certificate{}, "", err
	}
	return tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key}, fmt.Sprintf("%x", sha256.Sum256(der)), nil
}

type connectionProfile struct{ URL, Token, Fingerprint string }

func writeProfile(path string, profile connectionProfile) error {
	f, err := os.CreateTemp(filepath.Dir(path), ".rf4-pair-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	err = json.NewEncoder(f).Encode(profile)
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	return os.Rename(f.Name(), path)
}
func runAdmin() error {
	flags := flag.NewFlagSet("rf4-go-admin", flag.ContinueOnError)
	listen := flags.String("listen", "", "Ubuntu LAN address and port, e.g. 192.168.1.20:19443")
	dbfile := flags.String("db", "", "existing game SQLite file")
	profile := flags.String("pair", "rf4-admin.json", "output connection file (private, replaced on startup)")
	if err := flags.Parse(os.Args[2:]); err != nil {
		return err
	}
	host, _, err := net.SplitHostPort(*listen)
	ip := net.ParseIP(host)
	if err != nil || ip == nil || ip.IsUnspecified() {
		return errors.New("请用 -listen 指定 Ubuntu 的实际 IP:端口")
	}
	fi, err := os.Stat(*dbfile)
	if err != nil || !fi.Mode().IsRegular() {
		return errors.New("请用 -db 指定游戏服务正在使用的账号数据库")
	}
	// Never replace a database or another existing file with a pairing profile.
	if old, e := os.Lstat(*profile); e == nil {
		if !old.Mode().IsRegular() || os.SameFile(fi, old) || old.Size() > 4096 {
			return errors.New("连接文件路径已被占用")
		}
		var p connectionProfile
		raw, e := os.ReadFile(*profile)
		if e != nil || json.Unmarshal(raw, &p) != nil || len(p.Token) != 64 || len(p.Fingerprint) != 64 {
			return errors.New("已有文件不是管理连接文件")
		}
	} else if !os.IsNotExist(e) {
		return e
	}
	path, err := filepath.Abs(*dbfile)
	if err != nil {
		return err
	}
	path = filepath.ToSlash(path)
	if !strings.HasPrefix(path, "/") {
		path = "/" + path
	}
	u := url.URL{Scheme: "file", Path: path}
	q := u.Query()
	q.Set("mode", "rw")
	q.Set("_pragma", "busy_timeout(5000)")
	q.Set("_txlock", "immediate")
	u.RawQuery = q.Encode()
	db, err := sql.Open("sqlite", u.String())
	if err != nil {
		return err
	}
	defer db.Close()
	db.SetMaxOpenConns(1)
	for _, query := range []string{"SELECT userid,name,login_name,level,exp,money,gold FROM accounts LIMIT 0", "SELECT userid,category,progress FROM skill_state LIMIT 0"} {
		rows, e := db.Query(query)
		if e != nil {
			return fmt.Errorf("账号库未就绪: %w", e)
		}
		rows.Close()
	}
	cat, err := loadWeekly()
	if err != nil {
		return err
	}
	cert, pin, err := adminCertificate(host)
	if err != nil {
		return err
	}
	ln, err := net.Listen("tcp", *listen)
	if err != nil {
		return err
	}
	defer ln.Close()
	secret := hex.EncodeToString(randomBytes(32))
	if err = writeProfile(*profile, connectionProfile{"https://" + ln.Addr().String(), secret, pin}); err != nil {
		return err
	}
	srv := http.Server{Handler: &adminAPI{db, secret, cat}, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 12 * time.Second, WriteTimeout: 15 * time.Second, IdleTimeout: 20 * time.Second, MaxHeaderBytes: 8192}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	done := make(chan error, 1)
	go func() {
		done <- srv.Serve(tls.NewListener(ln, &tls.Config{MinVersion: tls.VersionTLS12, Certificates: []tls.Certificate{cert}}))
	}()
	log.Printf("管理地址 https://%s；请将 %s 安全传给管理电脑并导入。", ln.Addr(), *profile)
	select {
	case err = <-done:
		return err
	case <-ctx.Done():
		shutdown, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		return srv.Shutdown(shutdown)
	}
}
