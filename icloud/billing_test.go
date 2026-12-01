package icloud

import (
	"context"
	"errors"
	"howett.net/plist"
	"io"
	"net/http"
	"net/url"
	"strings"
	"testing"
)

const fixtureBillingHTML = `<form method="post" action="/WebObjects/MZFinance.woa/wo/fixture"><input type="hidden" name="card-type-id" value="0"><input name="opaque" value="keep"><input id="street1" name="street"><input id="city" name="city"><input id="postalcode" name="zip"><input id="phone1AreaCode" name="area"><input id="phone1Number" name="phone"><select name="state"><option value="fixture-state">Ohio</option></select><input type="submit" name="done" value="Done"></form>`

func fixtureBilling() *USBillingProfile {
	return &USBillingProfile{AppleID: "owner@example.test", Country: "US", Street: "1 Example Way", City: "Example City", State: "OH", Postal: "43105", Area: "503", Phone: "5550100"}
}

func TestBillingFormBoundaries(t *testing.T) {
	b := fixtureBilling()
	if !b.Valid() {
		t.Fatal("valid fixture rejected")
	}
	_, fields, err := billingForm([]byte(fixtureBillingHTML), *b)
	if err != nil || fields.Get("opaque") != "keep" || fields.Get("state") != "fixture-state" || fields.Get("street") != b.Street || fields.Get("phone") != b.Phone {
		t.Fatal("form fields lost", err)
	}
	for _, data := range []string{fixtureBillingHTML + fixtureBillingHTML, strings.Replace(fixtureBillingHTML, `value="0"`, `value="1"`, 1), strings.Replace(fixtureBillingHTML, `id="phone1Number"`, `id="unknown"`, 1)} {
		if _, _, err := billingForm([]byte(data), *b); err == nil {
			t.Fatal("unrecognized form accepted")
		}
	}
	s := &StoreCommerceSession{identity: &storeSession{Pod: "50"}}
	for _, raw := range []string{"https://evil.example.test/WebObjects/MZFinance.woa/wo/fixture", "https://p51-buy.itunes.apple.com/WebObjects/MZFinance.woa/wo/fixture", "http://p50-buy.itunes.apple.com/WebObjects/MZFinance.woa/wo/fixture", "https://p50-buy.itunes.apple.com:444/WebObjects/MZFinance.woa/wo/fixture"} {
		if _, err := s.billingURL(raw, true); err == nil {
			t.Fatal("unsafe endpoint")
		}
	}
}

func TestBillingDefiniteRejectionAndReadbackGate(t *testing.T) {
	for _, mode := range []string{"success", "continuation", "timeout", "mismatch", "unrelated", "journal"} {
		t.Run(mode, func(t *testing.T) {
			b := fixtureBilling()
			buys, posts, intents := 0, 0, 0
			s := &StoreCommerceSession{identity: &storeSession{DSID: "123", PasswordToken: "fixture", GUID: "fixture", Pod: "50", StoreFront: "143441-1,29"}}
			s.client = &http.Client{Transport: testStoreTransport(func(r *http.Request) (*http.Response, error) {
				response := ""
				switch {
				case r.URL.Host == "init.itunes.apple.com":
					raw, _ := plist.Marshal(map[string]string{"accountSummaryGraphQL": "https://buy.itunes.apple.com/account/v1/summary/graphql", "codeDetails": "https://buy.itunes.apple.com/commerce/codeDetails", "redeemCodeSrv": "https://buy.itunes.apple.com/commerce/redeemCodeSrv"}, plist.XMLFormat)
					response = string(raw)
				case strings.HasSuffix(r.URL.Path, "/graphql"):
					street := b.Street
					if mode == "mismatch" && posts > 0 {
						street = "Wrong Street"
					}
					response = `{"data":{"account":{"appleId":"owner@example.test","country":"US"},"payments":{"balance":"$1.00","billingAddress":{"street1":"` + street + `","cityStateZip":"Example City, OH 43105","daytimePhone":"5035550100"}}}}`
				case strings.HasSuffix(r.URL.Path, "/buyProduct"):
					buys++
					value := map[string]any{"jingleDocType": "purchaseSuccess", "jingleAction": "purchaseProduct", "status": 0}
					if buys == 1 {
						code := "3017"
						if mode == "unrelated" {
							code = "5005"
						}
						value = map[string]any{"failureType": code, "dialog": map[string]any{"okButtonAction": map[string]any{"url": "https://p50-buy.itunes.apple.com/WebObjects/MZFinance.woa/wa/com.apple.jingle.app.finance.DirectAction/editAddress"}}}
					}
					raw, _ := plist.Marshal(value, plist.XMLFormat)
					response = string(raw)
				case strings.HasSuffix(r.URL.Path, "/list"):
					response = `{"active":[]}`
					if mode == "continuation" && posts > 0 {
						response = `{"active":[{"subscriptionId":"fixture-sub","displayName":"iCloud+"}]}`
					}
				case strings.HasSuffix(r.URL.Path, "/detail"):
					response = `{"storageAmount":"50 GB","isAutoRenewEnabled":true,"latestPlan":{"paidPrice":"$0.99"}}`
				case strings.HasSuffix(r.URL.Path, "/editAddress"):
					response = fixtureBillingHTML
				case strings.HasSuffix(r.URL.Path, "/wo/fixture"):
					posts++
					if intents != 1 {
						t.Fatal("form submitted before durable intent")
					}
					if mode == "timeout" {
						return nil, errors.New("fixture timeout")
					}
					body, _ := io.ReadAll(r.Body)
					fields, _ := url.ParseQuery(string(body))
					if fields.Get("opaque") != "keep" || fields.Get("street") != b.Street {
						t.Fatal("form changed")
					}
					response = "saved"
				default:
					t.Fatalf("unexpected request %s", r.URL.Path)
				}
				return &http.Response{StatusCode: 200, Header: http.Header{}, Request: r, Body: io.NopCloser(strings.NewReader(response))}, nil
			})}
			target := PurchaseTarget{Bytes: 53687091200, PriceMinor: 99, Currency: "USD", Period: "month"}
			info := &StoragePlanInfo{Plans: []StoragePlan{{Bytes: target.Bytes, Price: 99, Currency: "USD", Period: "month", Available: true}}}
			result, err := s.SubmitSkillPurchaseWithBilling(context.Background(), info, target, "", b, func(stage string) error {
				if stage == "billing-submit-intent" {
					intents++
					if mode == "journal" {
						return errors.New("fixture disk failure")
					}
				}
				return nil
			})
			if mode == "success" || mode == "continuation" {
				wantBuys := 2
				if mode == "continuation" {
					wantBuys = 1
				}
				if err != nil || result.State != "completed" || buys != wantBuys || posts != 1 {
					t.Fatal("verified billing did not continue", err, buys, posts)
				}
			} else {
				if err == nil || buys != 1 || posts > 1 {
					t.Fatal("unconfirmed result replayed", err, buys, posts)
				}
				if (mode == "unrelated" || mode == "journal") && posts != 0 {
					t.Fatal("unauthorized form write")
				}
			}
		})
	}
}
