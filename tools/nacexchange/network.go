package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/netip"
	"time"
)

func nacPublicIPv4(address netip.Addr) bool {
	return address.Is4() && address.IsGlobalUnicast() && !address.IsPrivate() && !netip.MustParsePrefix("198.18.0.0/15").Contains(address)
}

// Only NAC's two public hostnames use this resolver. Host/SNI and Apple TLS
// verification stay unchanged; browser/system DNS and Clash are untouched.
func resolveNACIPv4(ctx context.Context, host string, lookup func(context.Context, string, string) ([]netip.Addr, error), transport http.RoundTripper) ([]netip.Addr, error) {
	if host != "static.ess.apple.com" && host != "identity.ess.apple.com" {
		return nil, errors.New("NAC hostname not allowed")
	}
	lookupCtx, cancel := context.WithTimeout(ctx, 3*time.Second)
	addresses, _ := lookup(lookupCtx, "ip4", host)
	cancel()
	var valid []netip.Addr
	for _, address := range addresses {
		if nacPublicIPv4(address) {
			valid = append(valid, address)
		}
	}
	if len(valid) > 0 {
		return valid, nil
	}
	ctx, cancel = context.WithTimeout(ctx, 6*time.Second)
	defer cancel()
	// AliDNS's documented public JSON DoH API receives only the hostname.
	req, _ := http.NewRequestWithContext(ctx, http.MethodGet, "https://dns.alidns.com/resolve?name="+host+"&type=A", nil)
	client := &http.Client{Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	resp, err := client.Do(req)
	if err != nil {
		return nil, errors.New("NAC DNS unavailable")
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return nil, errors.New("NAC DNS unavailable")
	}
	var reply struct {
		Status *int
		Answer []struct {
			Type int
			Data string
		}
	}
	if json.NewDecoder(io.LimitReader(resp.Body, 64<<10)).Decode(&reply) != nil || reply.Status == nil || *reply.Status != 0 {
		return nil, errors.New("NAC DNS response invalid")
	}
	for _, answer := range reply.Answer {
		address, err := netip.ParseAddr(answer.Data)
		if err == nil && answer.Type == 1 && nacPublicIPv4(address) {
			valid = append(valid, address)
		}
		if len(valid) == 2 {
			break
		}
	}
	if len(valid) == 0 {
		return nil, errors.New("NAC DNS has no public IPv4")
	}
	return valid, nil
}

func useNACDNS(transport *http.Transport) func() {
	dnsTransport := transport.Clone()
	dial := transport.DialContext
	transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		host, port, err := net.SplitHostPort(address)
		if err != nil || (host != "static.ess.apple.com" && host != "identity.ess.apple.com") {
			return dial(ctx, network, address)
		}
		addresses, err := resolveNACIPv4(ctx, host, net.DefaultResolver.LookupNetIP, dnsTransport)
		if err != nil {
			return nil, err
		}
		for _, candidate := range addresses {
			var conn net.Conn
			attempt, cancel := context.WithTimeout(ctx, 8*time.Second)
			conn, err = dial(attempt, "tcp4", net.JoinHostPort(candidate.String(), port))
			cancel()
			if err == nil {
				return conn, nil
			}
			if ctx.Err() != nil {
				break
			}
		}
		return nil, err
	}
	return dnsTransport.CloseIdleConnections
}
