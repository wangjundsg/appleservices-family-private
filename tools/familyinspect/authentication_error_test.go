package main

import (
	"errors"
	"fmt"
	"io"
	"strings"
	"testing"

	"github.com/Laky-64/appleservices/gsa"
)

func TestFamilyAuthenticationFailurePreservesCodeWithoutPrivateMessage(t *testing.T) {
	err := familyAuthenticationError(&gsa.AuthenticationError{HTTPStatus: 200, Code: -20101, ServerMessage: "private-account-response"})
	if !strings.Contains(err.Error(), "HTTP=200 code=-20101") || strings.Contains(err.Error(), "private-account") {
		t.Fatal("lost refusal code or leaked private response")
	}
	if strings.Contains(familyAuthenticationError(errors.New("private transport details")).Error(), "private") {
		t.Fatal("unclassified error leaked")
	}
	if !strings.Contains(familyAuthenticationError(fmt.Errorf("private URL: %w", io.EOF)).Error(), "transport failed (EOF)") {
		t.Fatal("lost transport category")
	}
}
