package items

import (
	"errors"
	"testing"
)

func TestApplyAllowedTransitions(t *testing.T) {
	cases := []struct {
		name    string
		from    State
		action  Action
		want    State
		wantErr bool
	}{
		{"pending→private", Pending, ConfirmPrivate, Private, false},
		{"pending→shared", Pending, ConfirmShared, Shared, false},
		{"pending→rejected(reject)", Pending, Reject, Rejected, false},
		{"pending→rejected(forget)", Pending, Forget, Rejected, false},
		{"private→shared", Private, ConfirmShared, Shared, false},
		{"private→rejected(reject)", Private, Reject, Rejected, false},
		{"private→rejected(forget)", Private, Forget, Rejected, false},
		{"shared→private(unshare)", Shared, Unshare, Private, false},
		{"shared→rejected(forget)", Shared, Forget, Rejected, false},
		{"rejected→private(改判)", Rejected, ConfirmPrivate, Private, false},
		{"rejected→shared(改判)", Rejected, ConfirmShared, Shared, false},

		{"private→private 非法", Private, ConfirmPrivate, "", true},
		{"shared→shared 非法", Shared, ConfirmShared, "", true},
		{"rejected→rejected 非法", Rejected, Reject, "", true},
		{"private→unshare 非法", Private, Unshare, "", true},
		{"pending→unshare 非法", Pending, Unshare, "", true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := Apply(tc.from, tc.action)
			if tc.wantErr {
				if !errors.Is(err, ErrInvalidTransition) {
					t.Fatalf("要 ErrInvalidTransition，得到 %v", err)
				}
				return
			}
			if err != nil {
				t.Fatalf("Apply：%v", err)
			}
			if got != tc.want {
				t.Fatalf("%s --%s--> %s，要 %s", tc.from, tc.action, got, tc.want)
			}
		})
	}
}

func TestParseAction(t *testing.T) {
	for _, raw := range []string{"confirm_private", "confirm_shared", "reject", "unshare", "forget"} {
		if _, err := ParseAction(raw); err != nil {
			t.Fatalf("ParseAction(%q)：%v", raw, err)
		}
	}
	if _, err := ParseAction("edit"); !errors.Is(err, ErrUnknownAction) {
		t.Fatalf("未知动作要 ErrUnknownAction，得到 %v", err)
	}
}

func TestUnknownActionOnApply(t *testing.T) {
	if _, err := Apply(Pending, Action("edit")); !errors.Is(err, ErrUnknownAction) {
		t.Fatalf("要 ErrUnknownAction，得到 %v", err)
	}
}
