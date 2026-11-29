package main

import (
	"context"
	"io"
	"net/http"
	"net/netip"
	"strings"
	"testing"
)

type dnsReply func(*http.Request) (*http.Response, error)

func (f dnsReply) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestNACRejectsFakeIPAndUsesVerifiedDoH(t *testing.T) {
	lookup := func(context.Context, string, string) ([]netip.Addr, error) {
		return []netip.Addr{netip.MustParseAddr("198.18.0.101")}, nil
	}
	calls := 0
	transport := dnsReply(func(r *http.Request) (*http.Response, error) {
		calls++
		if r.URL.Scheme != "https" || r.URL.Host != "dns.alidns.com" || r.URL.Query().Get("name") != "static.ess.apple.com" {
			t.Fatal("unexpected DNS request")
		}
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"Status":0,"Answer":[{"type":1,"data":"198.18.0.1"},{"type":1,"data":"127.0.0.1"},{"type":1,"data":"17.253.85.131"}]}`))}, nil
	})
	got, err := resolveNACIPv4(context.Background(), "static.ess.apple.com", lookup, transport)
	if err != nil || len(got) != 1 || got[0].String() != "17.253.85.131" || calls != 1 {
		t.Fatalf("resolution: %v %v", got, err)
	}
	if _, err = resolveNACIPv4(context.Background(), "other.example", lookup, transport); err == nil || calls != 1 {
		t.Fatal("resolver escaped NAC scope")
	}
}

func TestNACSystemPublicIPv4NeedsNoFallback(t *testing.T) {
	lookup := func(context.Context, string, string) ([]netip.Addr, error) {
		return []netip.Addr{netip.MustParseAddr("17.145.53.1")}, nil
	}
	got, err := resolveNACIPv4(context.Background(), "identity.ess.apple.com", lookup, dnsReply(func(*http.Request) (*http.Response, error) { t.Fatal("unexpected fallback"); return nil, nil }))
	if err != nil || len(got) != 1 {
		t.Fatal(got, err)
	}
	for _, address := range []string{"198.18.0.1", "198.19.255.254", "10.0.0.1", "127.0.0.1", "::1", "0.0.0.0", "224.0.0.1"} {
		if nacPublicIPv4(netip.MustParseAddr(address)) {
			t.Fatal("accepted non-public IPv4", address)
		}
	}
}

func TestNACInvalidDNSFailsClosed(t *testing.T) {
	for _, body := range []string{`{}`, `{"Status":3}`, `{"Status":0,"Answer":[{"type":1,"data":"198.18.0.1"}]}`, `invalid`} {
		_, err := resolveNACIPv4(context.Background(), "identity.ess.apple.com", func(context.Context, string, string) ([]netip.Addr, error) { return nil, nil }, dnsReply(func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(body))}, nil
		}))
		if err == nil {
			t.Fatal("accepted invalid DNS response")
		}
	}
}
