package gsa

import (
	"context"
	"crypto/tls"
	"errors"
	"io"
	"net"
	"net/http"
	"net/netip"
	"strings"
	"testing"
)

func TestGSAScopedTLSKeepsVerificationAndTLS13(t *testing.T) {
	t.Setenv("APPLESERVICES_ACTIVATION_IPV4", "1")
	tr := newAuthenticationTransport()
	cfg := tr.gsa.TLSClientConfig
	if cfg.InsecureSkipVerify || cfg.RootCAs == nil || (cfg.MaxVersion != 0 && cfg.MaxVersion < tls.VersionTLS13) || len(cfg.CurvePreferences) != 2 || cfg.CurvePreferences[0] != tls.X25519 {
		t.Fatal("GSA compatibility profile weakened TLS verification or disabled TLS 1.3")
	}
	if len(tr.shared.TLSClientConfig.CurvePreferences) != 0 {
		t.Fatal("changed unrelated Apple transport")
	}
}

func TestGSARealIPv4PinsValidatedAddressWithoutChangingOtherDials(t *testing.T) {
	var calls []string
	tr := &http.Transport{DialContext: func(_ context.Context, network, address string) (net.Conn, error) {
		calls = append(calls, network+" "+address)
		return nil, io.EOF
	}}
	lookups := 0
	pin := configureGSARealIPv4(tr, func(context.Context) ([]netip.Addr, error) {
		lookups++
		return []netip.Addr{netip.MustParseAddr("198.18.0.80"), netip.MustParseAddr("::1"), netip.MustParseAddr("17.1.2.3")}, nil
	})
	for i := 0; i < 2; i++ {
		_, _ = tr.DialContext(context.Background(), "tcp", "gsa.apple.com:443")
	}
	_, _ = tr.DialContext(context.Background(), "tcp", "proxy.example.test:7897")
	if lookups != 1 || strings.Join(calls, ";") != "tcp4 17.1.2.3:443;tcp4 17.1.2.3:443;tcp proxy.example.test:7897" {
		t.Fatalf("unexpected resolution/dial: lookups=%d dials=%v", lookups, calls)
	}
	pin(netip.MustParseAddr("17.1.2.4"))
	_, _ = tr.DialContext(context.Background(), "tcp", "gsa.apple.com:443")
	if lookups != 1 || calls[len(calls)-1] != "tcp4 17.1.2.4:443" {
		t.Fatal("verified recovery address was not retained")
	}
}

func TestGSARealIPv4DoesNotFallBackToFakeIPOrCacheFailedLookup(t *testing.T) {
	dials, lookups := 0, 0
	tr := &http.Transport{DialContext: func(context.Context, string, string) (net.Conn, error) { dials++; return nil, io.EOF }}
	configureGSARealIPv4(tr, func(context.Context) ([]netip.Addr, error) {
		lookups++
		if lookups == 1 {
			return nil, errors.New("temporary DNS failure")
		}
		if lookups == 2 {
			return []netip.Addr{netip.MustParseAddr("198.18.0.80")}, nil
		}
		return []netip.Addr{netip.MustParseAddr("17.1.2.3")}, nil
	})
	for i := 0; i < 3; i++ {
		_, err := tr.DialContext(context.Background(), "tcp", "gsa.apple.com:443")
		if err == nil {
			t.Fatal("expected failure")
		}
	}
	if dials != 1 || lookups != 3 {
		t.Fatalf("dials=%d lookups=%d", dials, lookups)
	}
}

type dnsRoundTripFunc func(*http.Request) (*http.Response, error)

func (f dnsRoundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestGSAResolverFallsBackWhenFirstServiceRejects(t *testing.T) {
	var hosts []string
	transport := dnsRoundTripFunc(func(r *http.Request) (*http.Response, error) {
		hosts = append(hosts, r.URL.Hostname())
		if len(hosts) == 1 {
			return nil, io.EOF
		}
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"Status":0,"Answer":[{"type":1,"data":"17.1.2.3"}]}`)), Header: make(http.Header)}, nil
	})
	ips, err := resolveGSAFallbackWithResolver(context.Background(), transport, func(context.Context, string, string) ([]netip.Addr, error) {
		return []netip.Addr{netip.MustParseAddr("198.18.0.80")}, nil
	})
	if err != nil || len(ips) != 1 || strings.Join(hosts, ";") != "cloudflare-dns.com;dns.alidns.com" {
		t.Fatalf("resolver failover: %v %v %v", hosts, ips, err)
	}
}
