package main

import (
	"crypto/hmac"
	"crypto/sha512"
	"encoding/hex"
	"encoding/json"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

func (i issuer) signature(s string) string {
	m := hmac.New(sha512.New, i.key)
	m.Write([]byte(s))
	return hex.EncodeToString(m.Sum(nil))
}
func (i issuer) verify(token string) (int64, bool) {
	sig, suffix, ok := strings.Cut(token, "|")
	if !ok || !hmac.Equal([]byte(sig), []byte(i.signature(suffix))) {
		return 0, false
	}
	parts := strings.Split(suffix, "|")
	if len(parts) != 3 {
		return 0, false
	}
	exp, e := strconv.ParseInt(parts[0], 10, 64)
	uid, u := strconv.ParseInt(parts[1], 10, 64)
	return uid, e == nil && u == nil && uid > 0 && exp > time.Now().Unix()
}

type service struct {
	accounts     *accounts
	tokens       issuer
	host         string
	port         int
	registration bool
	catalog      *catalog
	online       onlineHub
	clock        onlineClock
}

func (s *service) trusted(r *http.Request) bool {
	target, err := url.Parse("https://" + r.Host)
	if err != nil || target.User != nil || target.Path != "" {
		return false
	}
	host := target.Hostname()
	ip := net.ParseIP(host)
	if !strings.EqualFold(host, s.host) && !strings.EqualFold(host, "localhost") && (ip == nil || !ip.IsLoopback()) {
		return false
	}
	if strings.EqualFold(r.Header.Get("Sec-Fetch-Site"), "cross-site") {
		return false
	}
	if origin := r.Header.Get("Origin"); origin != "" {
		u, e := url.Parse(origin)
		if e != nil || u.Scheme != "https" || !strings.EqualFold(u.Hostname(), host) || u.User != nil {
			return false
		}
		port := func(u *url.URL) string {
			if u.Port() == "" {
				return "443"
			}
			return u.Port()
		}
		return port(u) == port(target)
	}
	return true
}

func reply(w http.ResponseWriter, status int, mime string, data []byte) {
	w.Header().Set("Content-Type", mime+"; charset=utf-8")
	w.Header().Set("Content-Length", strconv.Itoa(len(data)))
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Connection", "close")
	w.WriteHeader(status)
	w.Write(data)
}
func jsonReply(w http.ResponseWriter, status int, data any) {
	b, _ := json.Marshal(data)
	reply(w, status, "application/json", b)
}
func reject(w http.ResponseWriter, status int, code string) {
	jsonReply(w, status, map[string]any{"success": false, "error": code})
}
