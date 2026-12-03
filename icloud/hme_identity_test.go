package icloud

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestHMEIdentityRequiresSuccessfulBoundReadback(t *testing.T) {
	calls, status := 0, http.StatusOK
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		if r.URL.Path != "/v2/hme/list" || r.URL.Query().Get("dsid") != "12345" {
			t.Error("readback used wrong identity")
		}
		w.WriteHeader(status)
		_, _ = w.Write([]byte(`{"success":true,"result":{"selectedForwardTo":"target@example.test"}}`))
	}))
	defer server.Close()
	c, err := NewHideMyEmailClient(t.TempDir(), "fixture@example.test")
	if err != nil {
		t.Fatal(err)
	}
	c.http = server.Client()
	c.session = hmeSession{AppleID: "other@example.test", DSID: "12345", ServiceURL: server.URL, ClientID: "fixture"}
	if _, dsid, err := c.ListWithIdentity(context.Background()); err == nil || dsid != "" || calls != 0 {
		t.Fatal("unbound saved identity accepted")
	}
	c.session.AppleID = c.appleID
	info, dsid, err := c.ListWithIdentity(context.Background())
	if err != nil || dsid != "12345" || info.SelectedForward != "target@example.test" || calls != 1 {
		t.Fatal("successful bound readback failed", err)
	}
	status = http.StatusUnauthorized
	if info, dsid, err := c.ListWithIdentity(context.Background()); err == nil || info != nil || dsid != "" {
		t.Fatal("failed read returned saved identity")
	}
}
