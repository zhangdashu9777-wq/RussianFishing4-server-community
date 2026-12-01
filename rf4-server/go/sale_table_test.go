package main

import (
	"encoding/hex"
	"os"
	"strings"
	"testing"
)

func TestSaleTableMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/sale_table.hex")
	if err != nil {
		t.Fatal(err)
	}
	got, err := testService(t).saleTable()
	if err != nil {
		t.Fatal(err)
	}
	if hex.EncodeToString(got) != strings.TrimSpace(string(raw)) {
		t.Fatalf("22/5\n go %x\n py %s", got, raw)
	}
}
