package icloud

import (
	"context"
	"encoding/json"
	"errors"
	"golang.org/x/net/html"
	"net/http"
	"net/url"
	"regexp"
	"strings"
)

type USBillingProfile struct {
	AppleID string `json:"appleId"`
	Country string `json:"country"`
	Street  string `json:"street1"`
	City    string `json:"city"`
	State   string `json:"state"`
	Postal  string `json:"postalCode"`
	Area    string `json:"phoneArea"`
	Phone   string `json:"phoneNumber"`
}

var usStateNames = strings.Split("AL=Alabama|AK=Alaska|AZ=Arizona|AR=Arkansas|CA=California|CO=Colorado|CT=Connecticut|DE=Delaware|DC=District of Columbia|FL=Florida|GA=Georgia|HI=Hawaii|ID=Idaho|IL=Illinois|IN=Indiana|IA=Iowa|KS=Kansas|KY=Kentucky|LA=Louisiana|ME=Maine|MD=Maryland|MA=Massachusetts|MI=Michigan|MN=Minnesota|MS=Mississippi|MO=Missouri|MT=Montana|NE=Nebraska|NV=Nevada|NH=New Hampshire|NJ=New Jersey|NM=New Mexico|NY=New York|NC=North Carolina|ND=North Dakota|OH=Ohio|OK=Oklahoma|OR=Oregon|PA=Pennsylvania|RI=Rhode Island|SC=South Carolina|SD=South Dakota|TN=Tennessee|TX=Texas|UT=Utah|VT=Vermont|VA=Virginia|WA=Washington|WV=West Virginia|WI=Wisconsin|WY=Wyoming", "|")

func (b USBillingProfile) stateName() string {
	for _, item := range usStateNames {
		pair := strings.SplitN(item, "=", 2)
		if pair[0] == b.State {
			return pair[1]
		}
	}
	return ""
}
func (b USBillingProfile) Valid() bool {
	return b.AppleID != "" && b.Country == "US" && b.stateName() != "" && strings.TrimSpace(b.Street) != "" && len(b.Street) <= 150 && strings.TrimSpace(b.City) != "" && len(b.City) <= 80 && regexp.MustCompile(`^\d{5}(-\d{4})?$`).MatchString(b.Postal) && regexp.MustCompile(`^[2-9]\d{2}$`).MatchString(b.Area) && regexp.MustCompile(`^[2-9]\d{6}$`).MatchString(b.Phone)
}

// The returned URL stays private and is never included in an error or journal.
type BillingRequiredError struct{ endpoint string }

func (e *BillingRequiredError) Error() string { return "subscription_billing_required" }
func billingFailure(response map[string]any) error {
	dialog, _ := response["dialog"].(map[string]any)
	action, _ := dialog["okButtonAction"].(map[string]any)
	endpoint, _ := action["url"].(string)
	return &BillingRequiredError{endpoint: endpoint}
}

func (s *StoreCommerceSession) billingURL(raw string, form bool) (*url.URL, error) {
	u, err := url.Parse(raw)
	if err != nil || u.Scheme != "https" || u.User != nil || u.Fragment != "" || u.Port() != "" || u.Hostname() != "p"+s.identity.Pod+"-buy.itunes.apple.com" {
		return nil, errors.New("billing_endpoint_invalid")
	}
	if (!form && u.Path != "/WebObjects/MZFinance.woa/wa/com.apple.jingle.app.finance.DirectAction/editAddress") || (form && !strings.HasPrefix(u.Path, "/WebObjects/MZFinance.woa/wo/")) {
		return nil, errors.New("billing_endpoint_invalid")
	}
	return u, nil
}

func billingForm(data []byte, b USBillingProfile) (string, url.Values, error) {
	doc, err := html.Parse(strings.NewReader(string(data)))
	if err != nil {
		return "", nil, err
	}
	fields := url.Values{}
	ids := map[string]string{}
	action := ""
	forms := 0
	stateValue := ""
	var walk func(*html.Node, bool)
	walk = func(n *html.Node, inside bool) {
		attrs := map[string]string{}
		for _, a := range n.Attr {
			attrs[a.Key] = a.Val
		}
		if n.Type == html.ElementNode && n.Data == "form" {
			forms++
			inside = true
			action = attrs["action"]
			if !strings.EqualFold(attrs["method"], "post") {
				action = ""
			}
		}
		if inside && n.Type == html.ElementNode && n.Data == "input" && attrs["name"] != "" {
			typ := attrs["type"]
			if typ != "submit" || attrs["value"] == "Done" {
				fields.Set(attrs["name"], attrs["value"])
				ids[attrs["id"]] = attrs["name"]
			}
		}
		if inside && n.Data == "select" && attrs["name"] == "state" {
			for child := n.FirstChild; child != nil; child = child.NextSibling {
				if child.Data == "option" {
					label := ""
					for t := child.FirstChild; t != nil; t = t.NextSibling {
						if t.Type == html.TextNode {
							label += t.Data
						}
					}
					if strings.EqualFold(strings.TrimSpace(label), b.stateName()) || strings.TrimSpace(label) == b.State {
						for _, a := range child.Attr {
							if a.Key == "value" {
								stateValue = a.Val
							}
						}
					}
				}
			}
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			walk(c, inside)
		}
	}
	walk(doc, false)
	if forms != 1 || action == "" || fields.Get("card-type-id") != "0" || stateValue == "" {
		return "", nil, errors.New("billing_form_unrecognized")
	}
	for id, value := range map[string]string{"street1": b.Street, "city": b.City, "postalcode": b.Postal, "phone1AreaCode": b.Area, "phone1Number": b.Phone} {
		name := ids[id]
		if name == "" {
			return "", nil, errors.New("billing_form_unrecognized")
		}
		fields.Set(name, value)
	}
	fields.Set("state", stateValue)
	return action, fields, nil
}

func (s *StoreCommerceSession) verifyBilling(ctx context.Context, b USBillingProfile) error {
	endpoints, err := s.giftEndpoints(ctx)
	if err != nil {
		return err
	}
	data, err := s.giftRequest(ctx, endpoints["accountSummaryGraphQL"], map[string]string{"query": `query requestAccountSummary { account { appleId country } payments { billingAddress { street1 cityStateZip daytimePhone } } }`}, false)
	if err != nil {
		return err
	}
	var v struct {
		Errors json.RawMessage `json:"errors"`
		Data   struct {
			Account  struct{ AppleID, Country string }
			Payments struct {
				Billing struct {
					Street string `json:"street1"`
					City   string `json:"cityStateZip"`
					Phone  string `json:"daytimePhone"`
				} `json:"billingAddress"`
			}
		}
	}
	if json.Unmarshal(data, &v) != nil || (len(v.Errors) > 0 && string(v.Errors) != "null" && string(v.Errors) != "[]") {
		return errors.New("billing_readback_required")
	}
	digits := regexp.MustCompile(`\D`).ReplaceAllString(v.Data.Payments.Billing.Phone, "")
	actual := v.Data.Payments.Billing
	if !strings.EqualFold(v.Data.Account.AppleID, b.AppleID) || v.Data.Account.Country != "US" || !strings.EqualFold(strings.TrimSpace(actual.Street), b.Street) || !strings.Contains(strings.ToLower(actual.City), strings.ToLower(b.City)) || !strings.Contains(actual.City, b.Postal) || (digits != b.Area+b.Phone && digits != "1"+b.Area+b.Phone) {
		return errors.New("billing_readback_required")
	}
	return nil
}

// Only a definite 3017 rejection permits a new purchase after verified billing.
// The caller journals before submitting the form; ambiguous writes are not retried.
func (s *StoreCommerceSession) SubmitSkillPurchaseWithBilling(ctx context.Context, info *StoragePlanInfo, target PurchaseTarget, terms string, b *USBillingProfile, journal func(string) error) (*PurchaseResult, error) {
	if b != nil {
		if !b.Valid() {
			return nil, errors.New("billing_profile_invalid")
		}
		if _, err := s.ReadUSAccountCredit(ctx, b.AppleID); err != nil {
			return nil, err
		}
	}
	result, err := s.SubmitSkillPurchase(ctx, info, target, terms)
	var required *BillingRequiredError
	if !errors.As(err, &required) || b == nil {
		return result, err
	}
	if !b.Valid() || strings.Split(s.identity.StoreFront, "-")[0] != "143441" {
		return nil, errors.New("billing_profile_invalid")
	}
	before, checkErr := s.ReadSkillSubscription(ctx)
	if checkErr != nil || before.Present {
		return nil, errors.New("subscription_readback_required")
	}
	endpoint, err := s.billingURL(required.endpoint, false)
	if err != nil {
		return nil, err
	}
	q := endpoint.Query()
	q.Set("xToken", s.identity.PasswordToken)
	endpoint.RawQuery = q.Encode()
	data, _, err := s.skillRequest(ctx, http.MethodGet, endpoint.String(), "AppStore/3.0 (Macintosh; OS X 15.4.1; 24E263)", "", nil)
	if err != nil {
		return nil, err
	}
	action, fields, err := billingForm(data, *b)
	if err != nil {
		return nil, err
	}
	next, err := url.Parse(action)
	if err != nil {
		return nil, errors.New("billing_endpoint_invalid")
	}
	dest, err := s.billingURL(endpoint.ResolveReference(next).String(), true)
	if err != nil {
		return nil, err
	}
	if journal == nil {
		return nil, errors.New("billing_journal_required")
	}
	if err := journal("billing-submit-intent"); err != nil {
		return nil, err
	}
	_, _, err = s.skillRequest(ctx, http.MethodPost, dest.String(), "AppStore/3.0 (Macintosh; OS X 15.4.1; 24E263)", "application/x-www-form-urlencoded", []byte(fields.Encode()))
	if err != nil {
		return nil, err
	}
	if err := s.verifyBilling(ctx, *b); err != nil {
		return nil, err
	}
	if err := journal("billing-verified"); err != nil {
		return nil, err
	}
	// Verify again after the form; a continuation must never duplicate a purchase.
	after, err := s.ReadSkillSubscription(ctx)
	if err != nil {
		return nil, errors.New("subscription_readback_required")
	}
	if after.Present {
		if after.MatchesTarget(target) {
			return &PurchaseResult{State: "completed", HTTPStatus: 200}, nil
		}
		return nil, errors.New("subscription_readback_required")
	}
	return s.SubmitSkillPurchase(ctx, info, target, terms)
}
