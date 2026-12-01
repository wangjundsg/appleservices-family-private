package icloud

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"strings"
	"testing"

	"howett.net/plist"
)

func TestSkillStoreChildUsesIPv4WithoutProxy(t *testing.T) {
	t.Setenv("APPLESERVICES_ACTIVATION_IPV4", "1")
	t.Setenv("APPLESERVICES_SKILL_HTTP_PYTHON", "")
	original := http.DefaultTransport
	t.Cleanup(func() { http.DefaultTransport = original })
	storeDNSCache.Store("buy.itunes.apple.com", []netip.Addr{netip.MustParseAddr("17.1.2.3")})
	t.Cleanup(func() { storeDNSCache.Delete("buy.itunes.apple.com") })
	var networkUsed string
	http.DefaultTransport = &http.Transport{DialContext: func(_ context.Context, network, _ string) (net.Conn, error) {
		networkUsed = network
		return nil, errors.New("fixture dial stopped")
	}}
	for _, transport := range []http.RoundTripper{skillHTTPTransport(), skillMatchedHTTPTransport()} {
		tr := transport.(*http.Transport)
		_, _ = tr.DialContext(context.Background(), "tcp", "buy.itunes.apple.com:443")
		if networkUsed != "tcp4" || tr.Proxy != nil {
			t.Fatal("Store child lost direct IPv4 routing")
		}
	}
}

func TestSignedSkillStoreSignsEachChallengeBodyAndStopsOnApplicationHTTP(t *testing.T) {
	for _, status := range []int{400, 406, 429} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			calls := 0
			signer := &testStoreSigner{}
			client := &http.Client{Transport: testStoreTransport(func(req *http.Request) (*http.Response, error) {
				calls++
				body, _ := io.ReadAll(req.Body)
				if !bytes.Equal(body, signer.body) || req.Header.Get("X-Apple-ActionSignature") != "c2lnbmVk" || req.Header.Get("Content-Type") != "application/x-apple-plist" || req.Header.Get("Accept") != "*/*" {
					t.Fatal("signed request did not retain its exact body or response negotiation")
				}
				responseStatus := 200
				response := `<plist><dict><key>customerMessage</key><string>MZFinance.BadLogin.Configurator_message</string></dict></plist>`
				if calls == 2 {
					var fields map[string]any
					plist.Unmarshal(body, &fields)
					if fields["password"] != "test-password123456" || fields["guid"] != "TEST-GUID" {
						t.Fatal("challenge changed physical binding or omitted the new code")
					}
					responseStatus, response = status, ""
				}
				return &http.Response{StatusCode: responseStatus, Request: req, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(response))}, nil
			})}
			_, err := authenticateSkillStoreConfigured(context.Background(), client, "https://auth.itunes.apple.com/auth/v1/native/fast/", "TEST-GUID", "owner@example.test", "test-password", storeMacUserAgent, nil, signer, func() (string, error) { return "123456", nil })
			if err == nil || calls != 2 {
				t.Fatalf("application rejection was retried: calls=%d err=%v", calls, err)
			}
		})
	}
}

func TestSkillPurchasePreservesFullConfirmationAndVerifiesSubscription(t *testing.T) {
	buys := 0
	client := &http.Client{Transport: testStoreTransport(func(req *http.Request) (*http.Response, error) {
		var response []byte
		if req.Method == http.MethodPost {
			buys++
			if req.URL.Path != "/WebObjects/MZFinance.woa/wa/buyProduct" || req.Header.Get("User-Agent") != skillStoreAgent || req.Header.Get("X-Dsid") != "123" {
				t.Fatal("wrong native purchase request")
			}
			data, _ := io.ReadAll(req.Body)
			var body map[string]any
			if _, err := plist.Unmarshal(data, &body); err != nil {
				t.Fatal(err)
			}
			if body["storagePlanInBytes"] != uint64(53687091200) || body["appAdamId"] != "1581031638" {
				t.Fatal("skill offer fields or plist types changed")
			}
			if buys == 1 {
				u, _ := url.Parse(DirectStorageOfferURL("TEST-GUID"))
				q := u.Query()
				q.Set("hasConfirmAutoRenew", "true")
				q.Set("opaqueAppleField", "preserve-me")
				response, _ = plist.Marshal(map[string]any{"dialog": map[string]any{"dialogId": "SRVOrderManager.ConfirmBuyingAutoRenewingSubscription", "okButtonAction": map[string]any{"kind": "Buy", "buyParams": q.Encode()}}}, plist.XMLFormat)
			} else if buys == 2 {
				if body["opaqueAppleField"] != "preserve-me" || body["hasShownExtraConfirmationNeededForBuyRecurringItem"] != "true" {
					t.Fatal("Apple confirmation was reconstructed or incomplete")
				}
				response, _ = plist.Marshal(map[string]any{"jingleDocType": "purchaseSuccess", "jingleAction": "purchaseProduct", "status": 0}, plist.XMLFormat)
			} else {
				t.Fatal("purchase replayed")
			}
		} else if strings.HasSuffix(req.URL.Path, "/list") {
			response = []byte(`{"active":[{"subscriptionId":"test-subscription","displayName":"iCloud+"}]}`)
		} else {
			if req.URL.Query().Get("subscriptionId") != "test-subscription" {
				t.Fatal("wrong subscription selected")
			}
			response = []byte(`{"specialSubInfo":{"storageAmount":"50\u00a0GB","storageUsage":"0 KB"},"isAutoRenewEnabled":true,"latestPlan":{"displayName":"iCloud+ with 50 GB of storage","paidPrice":"\u00a56.00","expirationDate":1798822068000}}`)
		}
		return &http.Response{StatusCode: 200, Request: req, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(string(response)))}, nil
	})}
	s := &StoreCommerceSession{client: client, identity: &storeSession{DSID: "123", PasswordToken: "test-token", GUID: "TEST-GUID", StoreFront: "143465"}}
	target := PurchaseTarget{Bytes: 53687091200, PriceMinor: 600, Currency: "CNY", Period: "month"}
	info := &StoragePlanInfo{Plans: []StoragePlan{{Bytes: target.Bytes, Price: 600, Currency: "CNY", Period: "month", Available: true}}}
	r, err := s.SubmitSkillPurchase(context.Background(), info, target, "")
	if err != nil || r.State != "completed" || buys != 2 {
		t.Fatalf("native purchase failed: %v", err)
	}
	sub, err := s.ReadSkillSubscription(context.Background())
	if err != nil || !sub.Verified50GB || !sub.AutoRenew || sub.ExpiresAt != "2027-01-01T16:47:48Z" {
		t.Fatalf("actual paid storage not verified: %v", err)
	}
}

func TestSkillAuthenticationAppendsCodeOnlyAfterAppleChallenge(t *testing.T) {
	calls, codes := 0, 0
	client := &http.Client{Transport: testStoreTransport(func(req *http.Request) (*http.Response, error) {
		calls++
		data, _ := io.ReadAll(req.Body)
		var body map[string]any
		plist.Unmarshal(data, &body)
		want := "test-password"
		if calls == 2 {
			want += "123456"
		}
		if body["password"] != want {
			t.Fatal("code submitted before the challenge or omitted afterward")
		}
		response := `<plist><dict><key>customerMessage</key><string>MZFinance.BadLogin.Configurator_message</string></dict></plist>`
		h := http.Header{}
		if calls == 2 {
			response = `<plist><dict><key>dsPersonId</key><string>123</string><key>passwordToken</key><string>test-token</string></dict></plist>`
			h.Set("X-Set-Apple-Store-Front", "143465")
		}
		return &http.Response{StatusCode: 200, Header: h, Request: req, Body: io.NopCloser(strings.NewReader(response))}, nil
	})}
	s, err := authenticateSkillStoreClient(context.Background(), client, "TEST-GUID", "owner@example.test", "test-password", func() (string, error) { codes++; return "123456", nil })
	if err != nil || !s.MatchesAccount("123") || calls != 2 || codes != 1 {
		t.Fatalf("incorrect challenge continuation: %v", err)
	}
}

func TestMatchedSkillAuthenticationSignsOrderedReferenceWire(t *testing.T) {
	calls := 0
	signer := &testStoreSigner{}
	client := &http.Client{Transport: testStoreTransport(func(req *http.Request) (*http.Response, error) {
		calls++
		body, _ := io.ReadAll(req.Body)
		if !bytes.Equal(body, signer.body) {
			t.Fatal("matched request signature did not cover the exact transmitted XML")
		}
		wire := string(body)
		if strings.Index(wire, "<key>appleId</key>") > strings.Index(wire, "<key>attempt</key>") ||
			strings.Index(wire, "<key>attempt</key>") > strings.Index(wire, "<key>guid</key>") ||
			strings.Index(wire, "<key>guid</key>") > strings.Index(wire, "<key>password</key>") {
			t.Fatal("matched request did not preserve the verified XML field order")
		}
		want := "<string>test-password</string>"
		response := `<plist><dict><key>customerMessage</key><string>MZFinance.BadLogin.Configurator_message</string></dict></plist>`
		header := http.Header{}
		if calls == 2 {
			want = "<string>test-password123456</string>"
			response = `<plist><dict><key>dsPersonId</key><string>123</string><key>passwordToken</key><string>test-token</string></dict></plist>`
			header.Set("X-Set-Apple-Store-Front", "143465")
		}
		if !strings.Contains(wire, want) {
			t.Fatal("matched reference wire changed the challenge password")
		}
		return &http.Response{StatusCode: 200, Header: header, Request: req, Body: io.NopCloser(strings.NewReader(response))}, nil
	})}
	session, err := authenticateSkillStoreConfiguredMode(context.Background(), client, "https://buy.itunes.apple.com/WebObjects/MZFinance.woa/wa/authenticate", "TEST-GUID", "owner@example.test", "test-password", storeSAPUserAgent, nil, signer, true, func() (string, error) { return "123456", nil })
	if err != nil || calls != 2 || !session.MatchesAccount("123") {
		t.Fatalf("matched reference authentication failed: calls=%d err=%v", calls, err)
	}
}

func TestSkillAuthenticationReusesOneCodeAcrossRoutingResponses(t *testing.T) {
	calls, providerCalls := 0, 0
	client := &http.Client{Transport: testStoreTransport(func(req *http.Request) (*http.Response, error) {
		calls++
		body, _ := io.ReadAll(req.Body)
		var fields map[string]any
		plist.Unmarshal(body, &fields)
		response := `<plist><dict><key>customerMessage</key><string>MZFinance.BadLogin.Configurator_message</string></dict></plist>`
		status := 200
		header := http.Header{}
		switch calls {
		case 1:
			if fields["password"] != "test-password" {
				t.Fatal("code was sent before the Store challenge")
			}
		case 2, 3:
			if fields["password"] != "test-password123456" {
				t.Fatal("challenge code was not reused across routing responses")
			}
			status, response = 301, ""
		case 4:
			if fields["password"] != "test-password123456" {
				t.Fatal("successful retry omitted the retained challenge code")
			}
			response = `<plist><dict><key>dsPersonId</key><string>123</string><key>passwordToken</key><string>test-token</string></dict></plist>`
			header.Set("X-Set-Apple-Store-Front", "143465")
		}
		return &http.Response{StatusCode: status, Header: header, Request: req, Body: io.NopCloser(strings.NewReader(response))}, nil
	})}
	session, err := authenticateSkillStoreClient(context.Background(), client, "TEST-GUID", "owner@example.test", "test-password", func() (string, error) {
		providerCalls++
		return "123456", nil
	})
	if err != nil || calls != 4 || providerCalls != 1 || !session.MatchesAccount("123") {
		t.Fatalf("challenge code was not retained: calls=%d provider=%d err=%v", calls, providerCalls, err)
	}
}

func TestSkillSubscriptionMatchesUS50GB(t *testing.T) {
	info := &SkillSubscriptionInfo{StorageAmount: "50 GB", PaidPrice: "$0.99"}
	target := PurchaseTarget{Bytes: 50 * 1024 * 1024 * 1024, PriceMinor: 99, Currency: "USD", Period: "month"}
	if !info.MatchesTarget(target) {
		t.Fatal("US 50 GB subscription was not matched")
	}
	if info.MatchesTarget(PurchaseTarget{Bytes: target.Bytes, PriceMinor: 600, Currency: "CNY", Period: "month"}) {
		t.Fatal("US subscription matched the CN authorization")
	}
}
