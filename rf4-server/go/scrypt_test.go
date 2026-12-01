package main

import (
	"encoding/hex"
	"testing"
)

// Vectors from Python hashlib.scrypt.
func TestScryptMatchesPython(t *testing.T) {
	for _, c := range []struct {
		password, salt string
		n, p           int
		want           string
	}{
		{"pass", "saltsaltsaltsalt", 16384, 1, "98826010721863cedc7dfb6bec8098ad141da1a40719e7348c66c53db4a9c1d40c1f3013328c105685c0a447bda2e27445b05360052f848c61ce94ae5e6633fc"},
		{"", "NaCl", 1024, 16, "3f0ca2344531c2440c69bab9397fd30dd2ed72b47cb57e3ee83dba2c38318b12465ad8fde304e949fef187b9e1ca7cc8802c98c791322219b05959f503aa0235"},
	} {
		if got := hex.EncodeToString(scryptKey([]byte(c.password), []byte(c.salt), c.n, 8, c.p)); got != c.want {
			t.Fatalf("scrypt(%q) = %s", c.password, got)
		}
	}
}
