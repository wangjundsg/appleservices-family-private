package gsa

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/netip"
	"sync"
)

// Keep the hostname in HTTP, SNI and certificate verification. Only the scoped
// login dial uses real IPv4; other Apple clients and proxy endpoints are intact.
func configureGSARealIPv4(transport *http.Transport, resolve func(context.Context) ([]netip.Addr, error)) func(netip.Addr) {
	dial := transport.DialContext
	var mu sync.Mutex
	var pinned []netip.Addr
	transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		host, port, err := net.SplitHostPort(address)
		if err != nil || host != "gsa.apple.com" {
			return dial(ctx, network, address)
		}
		mu.Lock()
		if len(pinned) == 0 {
			addresses, resolveErr := resolve(ctx)
			if resolveErr == nil {
				for _, ip := range addresses {
					if validGSAAddress(ip) {
						pinned = append(pinned, ip)
					}
				}
			}
		}
		addresses := append([]netip.Addr(nil), pinned...)
		mu.Unlock()
		if len(addresses) == 0 {
			return nil, errors.New("GSA DNS has no validated public IPv4")
		}
		for _, ip := range addresses {
			conn, dialErr := dial(ctx, "tcp4", net.JoinHostPort(ip.String(), port))
			if dialErr == nil {
				return conn, nil
			}
			err = dialErr
		}
		return nil, err
	}
	return func(address netip.Addr) {
		if validGSAAddress(address) {
			mu.Lock()
			pinned = []netip.Addr{address}
			mu.Unlock()
		}
	}
}
