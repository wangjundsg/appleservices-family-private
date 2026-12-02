package gsa

import "testing"

func TestAuthenticationDisabledRequiresExplicitMessage(t *testing.T) {
	for _, tc := range []struct {
		message string
		want    bool
	}{
		{"Your account has been disabled for security reasons.", true},
		{"This Apple Account has been locked.", true},
		{"Your account is disabled.", true},
		{"Authentication failed", false}, {"HTTP 401", false}, {"Try again later", false},
	} {
		e := &AuthenticationError{ServerMessage: tc.message}
		if e.AccountDisabled() != tc.want {
			t.Errorf("classification mismatch: %q", tc.message)
		}
	}
}
