package icloud

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"regexp"
	"sync"
	"time"

	"github.com/Laky-64/appleservices/internal/activationenv"
)

var storePodHost = regexp.MustCompile(`^p[0-9]+-buy\.itunes\.apple\.com$`)
var storeDNSCache sync.Map // Immutable real addresses for this short-lived process.

func storeHostAllowed(host string) bool {
	return host == "fpinit.itunes.apple.com" || host == "s.mzstatic.com" || host == "init.itunes.apple.com" || host == "buy.itunes.apple.com" || host == "auth.itunes.apple.com" || host == "speedysub.itunes.apple.com" || storePodHost.MatchString(host)
}

func storePublicIPv4(address netip.Addr) bool {
	return address.Is4() && address.IsGlobalUnicast() && !address.IsPrivate() && !netip.MustParsePrefix("198.18.0.0/15").Contains(address)
}

func resolveStoreIPv4(ctx context.Context, host string, lookup func(context.Context, string, string) ([]netip.Addr, error), transport http.RoundTripper) ([]netip.Addr, error) {
	if !storeHostAllowed(host) {
		return nil, errors.New("unsupported Store DNS hostname")
	}
	child, cancel := context.WithTimeout(ctx, 3*time.Second)
	addresses, _ := lookup(child, "ip4", host)
	cancel()
	var valid []netip.Addr
	for _, address := range addresses {
		if storePublicIPv4(address) {
			valid = append(valid, address)
		}
	}
	if len(valid) > 0 {
		return valid, nil
	}
	child, cancel = context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	// Only public Apple hostnames reach the same public DNS service used by NAC.
	req, _ := http.NewRequestWithContext(child, http.MethodGet, "https://dns.alidns.com/resolve?name="+url.QueryEscape(host)+"&type=A", nil)
	client := &http.Client{Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	resp, err := client.Do(req)
	if err != nil {
		return nil, errors.New("Store DNS unavailable")
	}
	defer resp.Body.Close()
	var reply struct {
		Status *int
		Answer []struct {
			Type int
			Data string
		}
	}
	if resp.StatusCode != 200 || json.NewDecoder(io.LimitReader(resp.Body, 64<<10)).Decode(&reply) != nil || reply.Status == nil || *reply.Status != 0 {
		return nil, errors.New("Store DNS response invalid")
	}
	for _, answer := range reply.Answer {
		address, err := netip.ParseAddr(answer.Data)
		if err == nil && answer.Type == 1 && storePublicIPv4(address) {
			valid = append(valid, address)
		}
	}
	if len(valid) == 0 {
		return nil, errors.New("Store DNS has no real IPv4")
	}
	return valid, nil
}

func storeIPv4(ctx context.Context, host string) ([]netip.Addr, error) {
	if cached, ok := storeDNSCache.Load(host); ok {
		return cached.([]netip.Addr), nil
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	activationenv.ConfigureTransport(transport)
	defer transport.CloseIdleConnections()
	addresses, err := resolveStoreIPv4(ctx, host, net.DefaultResolver.LookupNetIP, transport)
	if err == nil {
		cached, _ := storeDNSCache.LoadOrStore(host, addresses)
		addresses = cached.([]netip.Addr)
	}
	return addresses, err
}

func configureStoreTransport(transport *http.Transport) {
	activationenv.ConfigureTransport(transport)
	if os.Getenv("APPLESERVICES_ACTIVATION_IPV4") != "1" {
		return
	}
	dial := transport.DialContext
	transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		host, port, err := net.SplitHostPort(address)
		if err != nil || !storeHostAllowed(host) {
			return nil, errors.New("unsupported Store connection")
		}
		addresses, err := storeIPv4(ctx, host)
		if err != nil {
			return nil, err
		}
		// Host, SNI and certificate verification still use the original URL.
		for _, real := range addresses {
			conn, dialErr := dial(ctx, "tcp4", net.JoinHostPort(real.String(), port))
			if dialErr == nil {
				return conn, nil
			}
			err = dialErr
		}
		return nil, err
	}
}
