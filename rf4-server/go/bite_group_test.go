package main

import "testing"

// handlers._wear_fish in_bite_group: arm 1..3 are the helper hook arms
// 1001-1004, 1005-1008, 1009-1012; arm 0 is the main line.
func TestInBiteGroup(t *testing.T) {
	arm := func(n int) *int { return &n }
	for _, c := range []struct {
		bite *biteFish
		slot int
		want bool
	}{
		{nil, 1005, true},
		{&biteFish{}, 300, true},
		{&biteFish{BiteArm: arm(2), BiteSlot: 1006}, 1005, true},
		{&biteFish{BiteArm: arm(2), BiteSlot: 1006}, 1008, true},
		{&biteFish{BiteArm: arm(2), BiteSlot: 1006}, 1004, false},
		{&biteFish{BiteArm: arm(2), BiteSlot: 1006}, 1009, false},
		{&biteFish{BiteArm: arm(2), BiteSlot: 1006}, 250, false},
		{&biteFish{BiteArm: arm(0), BiteSlot: 300}, 300, true},
		{&biteFish{BiteArm: arm(0), BiteSlot: 300}, 250, true},
		{&biteFish{BiteArm: arm(0), BiteSlot: 300}, 325, false},
		{&biteFish{BiteArm: arm(0), BiteSlot: 300}, 1002, false},
	} {
		if got := inBiteGroup(c.bite, c.slot); got != c.want {
			t.Fatalf("bite %+v slot %d: %v", c.bite, c.slot, got)
		}
	}
}
