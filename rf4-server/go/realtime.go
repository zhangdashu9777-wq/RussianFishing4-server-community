package main

import (
	"errors"
	"io"
	"net"
	"sync"
	"time"
)

type frame struct {
	kind byte
	wire uint64
	body []byte
}

func readFrame(r io.Reader) (frame, error) {
	var head [4]byte
	if _, err := io.ReadFull(r, head[:]); err != nil {
		return frame{}, err
	}
	n := le.Uint32(head[:])
	if n != 1 && (n < 9 || n > 8<<20) {
		return frame{}, errors.New("invalid frame size")
	}
	b := make([]byte, n)
	if _, err := io.ReadFull(r, b); err != nil {
		return frame{}, err
	}
	if n == 1 && b[0] == 2 {
		return frame{}, io.EOF
	}
	if n < 9 || b[0] > 1 || (b[0] == 1 && n != 9) {
		return frame{}, errors.New("invalid frame type")
	}
	return frame{b[0], le.Uint64(b[1:9]), b[9:]}, nil
}

func writeFrame(w io.Writer, kind byte, id uint64, body []byte) error {
	head := le.AppendUint32(nil, uint32(9+len(body)))
	head = le.AppendUint64(append(head, kind), id)
	if _, err := w.Write(head); err != nil {
		return err
	}
	if len(body) > 0 {
		_, err := w.Write(body)
		return err
	}
	return nil
}

func stream(token []byte) (*rcStream, error) {
	if len(token) == 0 {
		return nil, errors.New("empty stream key")
	}
	return newRC(token), nil
}

func envelope(marker int32, id uint32, payload []byte) []byte {
	b := le.AppendUint32([]byte{1}, uint32(marker))
	return append(le.AppendUint32(b, id), payload...)
}

// The outgoing RC4 stream, wire counter and server call ids are shared by
// request handling and timer-driven pushes, so every write holds mu.
type rtConn struct {
	mu      sync.Mutex
	conn    net.Conn
	in, out *rcStream
	wire    uint64
	pushID  uint32
	done    chan struct{}
	ended   chan struct{} // closed once the connection has fully ended
	token   string
	key     []byte
	lastAck uint64
	sent    map[uint64]uint64 // frame -> output stream position after it

	chatMu sync.Mutex
	chat   chatState
}

func (c *rtConn) send(b []byte) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.sendLocked(b)
}

func (c *rtConn) sendLocked(b []byte) error {
	c.conn.SetWriteDeadline(time.Now().Add(30 * time.Second))
	c.out.XORKeyStream(b, b)
	err := writeFrame(c.conn, 0, c.wire, b)
	if c.sent != nil {
		c.sent[c.wire] = c.out.Count
		if len(c.sent) > 512 {
			for k := range c.sent {
				if k+256 < c.wire {
					delete(c.sent, k)
				}
			}
		}
	}
	c.wire++
	return err
}

// hermes is the 0/1 reply to the client's plaintext hermes frame.
func (c *rtConn) hermes() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	err := c.sendLocked(envelope(-1, c.pushID, []byte{0, 1, 3, 3, '5', '2', '4', 0, 0, 1}))
	c.pushID++
	return err
}

func (c *rtConn) ack(wire uint64) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.conn.SetWriteDeadline(time.Now().Add(30 * time.Second))
	return writeFrame(c.conn, 1, wire, nil)
}

// push sends a server call request. It fails once the connection has ended.
func (c *rtConn) push(main, sub byte, payload []byte) error {
	select {
	case <-c.done:
		return net.ErrClosed
	default:
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	err := c.sendLocked(envelope(-1, c.pushID, append([]byte{main, sub}, payload...)))
	c.pushID++
	return err
}
