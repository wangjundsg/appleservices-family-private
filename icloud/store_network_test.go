package icloud

import (
	"context"
	"io"
	"net/http"
	"net/netip"
	"strings"
	"testing"
)

func TestStoreDNSRejectsFakeAndPrivateAddresses(t *testing.T) {
	lookup := func(context.Context, string, string) ([]netip.Addr, error) {
		return []netip.Addr{netip.MustParseAddr("198.18.0.128")}, nil
	}
	for _, tc := range []struct {
		body  string
		count int
	}{
		{`{"Status":0,"Answer":[{"type":1,"data":"198.18.0.1"},{"type":1,"data":"127.0.0.1"},{"type":1,"data":"17.1.2.3"}]}`, 1},
		{`{"Status":0,"Answer":[{"type":1,"data":"10.0.0.1"}]}`, 0},
		{`{"Status":3}`, 0},
	} {
		tr := testStoreTransport(func(r *http.Request) (*http.Response, error) {
			if r.URL.Host != "dns.alidns.com" || r.URL.Query().Get("name") != "buy.itunes.apple.com" || r.Header.Get("X-Token") != "" {
				t.Fatal("unexpected DNS request")
			}
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(tc.body))}, nil
		})
		addresses, err := resolveStoreIPv4(context.Background(), "buy.itunes.apple.com", lookup, tr)
		if len(addresses) != tc.count || (err == nil) != (tc.count > 0) {
			t.Fatal("unsafe or missing DNS result")
		}
	}
}

func TestStoreDNSUsesSystemRealIPv4AndRejectsOtherHosts(t *testing.T) {
	lookup := func(context.Context, string, string) ([]netip.Addr, error) {
		return []netip.Addr{netip.MustParseAddr("17.1.2.3")}, nil
	}
	tr := testStoreTransport(func(*http.Request) (*http.Response, error) { t.Fatal("unnecessary DNS HTTP request"); return nil, nil })
	addresses, err := resolveStoreIPv4(context.Background(), "buy.itunes.apple.com", lookup, tr)
	if err != nil || len(addresses) != 1 {
		t.Fatal("valid IPv4 discarded")
	}
	if _, err = resolveStoreIPv4(context.Background(), "example.invalid", lookup, tr); err == nil {
		t.Fatal("non-Store hostname accepted")
	}
}
