package dashboard

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"

	"gopkg.in/yaml.v3"
)

func validSubscriptionURL(raw string) bool {
	u, err := url.Parse(raw)
	return err == nil && u.Hostname() != "" && u.User == nil && (u.Scheme == "https" ||
		(u.Scheme == "http" && (u.Hostname() == "127.0.0.1" || u.Hostname() == "localhost" || u.Hostname() == "::1")))
}

func subscriptionNodes(data []byte) ([]map[string]any, error) {
	var document struct {
		Proxies []map[string]any `yaml:"proxies"`
	}
	if len(data) > 2<<20 || yaml.Unmarshal(data, &document) != nil || len(document.Proxies) == 0 || len(document.Proxies) > 2000 {
		return nil, errors.New("clash_yaml_subscription_required")
	}
	for _, node := range document.Proxies {
		if name, _ := node["name"].(string); name == "" || len(name) > 200 {
			return nil, errors.New("proxy_node_invalid")
		}
		if protocol, _ := node["type"].(string); protocol == "" || protocol == "direct" || protocol == "reject" {
			return nil, errors.New("proxy_node_invalid")
		}
		// Only node data crosses the boundary. Subscription rules, controllers,
		// scripts, provider downloads and tun settings are never imported.
		if _, err := json.Marshal(node); err != nil {
			return nil, errors.New("proxy_node_invalid")
		}
	}
	return document.Proxies, nil
}

func fetchSubscription(ctx context.Context, raw string) ([]map[string]any, error) {
	if !validSubscriptionURL(raw) {
		return nil, errors.New("subscription_url_invalid")
	}
	client := &http.Client{Timeout: 30 * time.Second, CheckRedirect: func(req *http.Request, via []*http.Request) error {
		if len(via) >= 3 || !validSubscriptionURL(req.URL.String()) {
			return errors.New("subscription_redirect_invalid")
		}
		return nil
	}}
	req, err := http.NewRequestWithContext(ctx, "GET", raw, nil)
	if err != nil {
		return nil, errors.New("subscription_url_invalid")
	}
	req.Header.Set("User-Agent", "clash.meta")
	response, err := client.Do(req)
	if err != nil {
		return nil, errors.New("subscription_fetch_failed")
	}
	defer response.Body.Close()
	if response.StatusCode != 200 {
		return nil, errors.New("subscription_fetch_failed")
	}
	data, err := io.ReadAll(io.LimitReader(response.Body, (2<<20)+1))
	if err != nil {
		return nil, errors.New("subscription_fetch_failed")
	}
	return subscriptionNodes(data)
}

func (s *Server) serveWorkbenchProxy(w http.ResponseWriter, r *http.Request, ctx context.Context, path string) {
	var request map[string]any
	if r.Method == "GET" && path == "proxies" {
		request = map[string]any{"operation": "proxies"}
	} else if r.Method == "POST" && path == "subscriptions/remove" {
		var body struct {
			ID string `json:"id"`
		}
		if !readJSON(w, r, &body) {
			return
		}
		request = map[string]any{"operation": "archive_subscription", "id": body.ID}
	} else if r.Method == "POST" && path == "subscriptions" {
		var body struct{ ID, Name, URL string }
		if !readJSON(w, r, &body) {
			return
		}
		if strings.TrimSpace(body.Name) == "" || len(body.Name) > 100 {
			workbenchError(w, errors.New("subscription_name_required"))
			return
		}
		if body.URL == "" && body.ID != "" {
			var saved struct {
				URL string `json:"url"`
			}
			if err := s.workbenchCall(ctx, map[string]any{"operation": "subscription_private", "id": body.ID}, &saved); err != nil {
				workbenchError(w, err)
				return
			}
			body.URL = saved.URL
		}
		nodes, err := fetchSubscription(ctx, body.URL)
		if err != nil {
			workbenchError(w, err)
			return
		}
		request = map[string]any{"operation": "save_subscription", "id": body.ID, "name": body.Name, "url": body.URL, "nodes": nodes}
	} else {
		http.NotFound(w, r)
		return
	}
	var result any
	if err := s.workbenchCall(ctx, request, &result); err != nil {
		workbenchError(w, err)
		return
	}
	json.NewEncoder(w).Encode(result)
}
