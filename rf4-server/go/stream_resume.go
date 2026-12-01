package main

import (
	"encoding/json"
	"errors"
	"os"
	"strconv"
	"sync"
	"time"
)

// Stream resume (rf4server.realtime): the client reconnects with handshake
// 0x0101 and keeps encrypting where its RC4 streams stopped, so each token's
// stream positions, call and frame counters and acknowledged frames outlive
// the connection for five minutes. A restarted client starts fresh streams;
// a client that resends unacknowledged requests is resynchronized.

const streamTTL = 300 * time.Second

// rcStream is wire.Rc4: standard RC4 that counts the bytes it has crypted.
type rcStream struct {
	S     [256]byte
	I, J  uint8
	Count uint64
}

func newRC(key []byte) *rcStream {
	r := &rcStream{}
	for i := range r.S {
		r.S[i] = byte(i)
	}
	var j uint8
	for i := 0; i < 256; i++ {
		j += r.S[i] + key[i%len(key)]
		r.S[i], r.S[j] = r.S[j], r.S[i]
	}
	return r
}

func (r *rcStream) XORKeyStream(dst, src []byte) {
	s, i, j := &r.S, r.I, r.J
	for k, b := range src {
		i++
		j += s[i]
		s[i], s[j] = s[j], s[i]
		dst[k] = b ^ s[s[i]+s[j]]
	}
	r.I, r.J = i, j
	r.Count += uint64(len(src))
}

// skip advances the stream by n bytes.
func (r *rcStream) skip(n uint64) {
	buf := make([]byte, 4096)
	for n > 0 {
		k := min(n, uint64(len(buf)))
		r.XORKeyStream(buf[:k], buf[:k])
		n -= k
	}
}

type streamState struct {
	In, Out rcStream
	Call    uint32
	Wire    uint64
	At      int64
	Ack     uint64
	Sent    map[string]uint64
}

var streamStore = struct {
	sync.Mutex
	states map[string]*streamState
	owners map[string]*rtConn
	path   string // empty: kept in memory only
}{states: map[string]*streamState{}, owners: map[string]*rtConn{}}

// loadStreams reads the saved states of still valid tokens.
func loadStreams(path string, valid func(string) bool) {
	streamStore.Lock()
	defer streamStore.Unlock()
	streamStore.path = path
	raw, err := os.ReadFile(path)
	if err != nil || len(raw) > 16<<20 {
		return
	}
	var saved map[string]*streamState
	if json.Unmarshal(raw, &saved) != nil {
		return
	}
	now := time.Now().Unix()
	for token, st := range saved {
		if st != nil && valid(token) && now-st.At >= 0 && now-st.At <= int64(streamTTL/time.Second) && st.Call >= 1 && st.Wire >= 1 {
			streamStore.states[token] = st
		}
	}
}

func flushStreamsLocked() {
	if streamStore.path == "" {
		return
	}
	raw, err := json.Marshal(streamStore.states)
	if err != nil {
		return
	}
	tmp := streamStore.path + ".tmp"
	if os.WriteFile(tmp, raw, 0o600) == nil {
		_ = os.Rename(tmp, streamStore.path)
	}
}

// snapshot copies the connection's stream position; rt.mu must be held.
func (c *rtConn) snapshot() *streamState {
	st := &streamState{In: *c.in, Out: *c.out, Call: c.pushID, Wire: c.wire, At: time.Now().Unix(), Ack: c.lastAck, Sent: map[string]uint64{}}
	for k, v := range c.sent {
		st.Sent[strconv.FormatUint(k, 10)] = v
	}
	return st
}

// claimStream makes rt the token's only connection: the old one gets a
// moment to drain the frames already received, then stops.
func claimStream(token string, rt *rtConn) error {
	streamStore.Lock()
	old := streamStore.owners[token]
	streamStore.Unlock()
	if old != nil && old != rt {
		time.Sleep(150 * time.Millisecond)
		old.conn.Close()
		select {
		case <-old.ended:
		case <-time.After(31 * time.Second):
			return errors.New("old connection did not end")
		}
	}
	streamStore.Lock()
	defer streamStore.Unlock()
	streamStore.owners[token] = rt
	return nil
}

// takeStream hands a reconnect the saved state, if it is recent.
func takeStream(token string) *streamState {
	streamStore.Lock()
	defer streamStore.Unlock()
	st := streamStore.states[token]
	delete(streamStore.states, token)
	if st == nil || time.Now().Unix()-st.At > int64(streamTTL/time.Second) {
		return nil
	}
	return st
}

// saveStream records the owner's position (and drops expired states).
func saveStream(rt *rtConn, release bool) {
	rt.mu.Lock()
	st := rt.snapshot()
	rt.mu.Unlock()
	streamStore.Lock()
	defer streamStore.Unlock()
	if streamStore.owners[rt.token] != rt {
		return
	}
	now := time.Now().Unix()
	for k, v := range streamStore.states {
		if now-v.At > int64(streamTTL/time.Second) {
			delete(streamStore.states, k)
		}
	}
	streamStore.states[rt.token] = st
	if release {
		delete(streamStore.owners, rt.token)
	}
	flushStreamsLocked()
}

// validRequest is an envelope this server can answer.
func validRequest(b []byte) bool {
	return len(b) >= 11 && b[0] == 1 && int32(le.Uint32(b[1:])) == -1 && b[9] >= 1 && b[9] <= 30 && b[10] >= 1 && b[10] <= 60
}

func validEnvelope(b []byte) bool {
	if len(b) < 9 || b[0] != 1 {
		return false
	}
	m := int32(le.Uint32(b[1:]))
	return m == -1 && len(b) >= 11 || m == -2 || m == -3
}

// resync is _resync_streams: find where the client's resent request sits
// in the last 4 KiB of the input stream, then rewind the output stream to
// just after the last acknowledged frame. rt.mu must be held.
func (c *rtConn) resync(raw []byte) []byte {
	total := c.in.Count
	if total == 0 || len(raw) == 0 {
		return nil
	}
	lo := uint64(0)
	if total > 4096 {
		lo = total - 4096
	}
	ks := make([]byte, total+uint64(len(raw)))
	newRC(c.key).XORKeyStream(ks, ks)
	plain := make([]byte, len(raw))
	for skip := int64(total); skip >= int64(lo); skip-- {
		if ks[skip] != raw[0]^1 {
			continue
		}
		for k := range raw {
			plain[k] = raw[k] ^ ks[uint64(skip)+uint64(k)]
		}
		if !validRequest(plain) {
			continue
		}
		in := newRC(c.key)
		in.skip(uint64(skip))
		body := make([]byte, len(raw))
		in.XORKeyStream(body, raw)
		out := newRC(c.key)
		pos, ok := c.sent[c.lastAck]
		if !ok {
			pos = uint64(skip)
		}
		out.skip(pos)
		c.in, c.out, c.wire = in, out, c.lastAck+1
		return body
	}
	return nil
}
