package dashboard

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestWorkbenchClashSubscriptionPreservesNodeAndIgnoresGlobalSettings(t *testing.T) {
	nodes, err := subscriptionNodes([]byte("mixed-port: 9999\ntun: {enable: true}\nproxies:\n  - {name: fixture, type: vmess, server: example.test, port: 443, uuid: synthetic, ws-opts: {path: /example}}\n"))
	if err != nil || len(nodes) != 1 || nodes[0]["type"] != "vmess" {
		t.Fatalf("nodes: %v", err)
	}
	if _, found := nodes[0]["tun"]; found {
		t.Fatal("global subscription settings leaked")
	}
	if _, err := subscriptionNodes([]byte("ss://not-an-http-proxy")); err == nil {
		t.Fatal("URI treated as HTTP proxy")
	}
}

func TestWorkbenchSubscriptionFetchUsesOnlyRequestedLocalEndpoint(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte("proxies:\n - {name: fixture, type: trojan, server: example.test, port: 443, password: synthetic}\n"))
	}))
	defer server.Close()
	nodes, err := fetchSubscription(context.Background(), server.URL)
	if err != nil || len(nodes) != 1 {
		t.Fatalf("fetch: %v", err)
	}
	for _, raw := range []string{"file:///private", "http://example.test/sub", "https://user:password@example.test/sub"} {
		if validSubscriptionURL(raw) {
			t.Fatal("invalid subscription URL accepted")
		}
	}
}
