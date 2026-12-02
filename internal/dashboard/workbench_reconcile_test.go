package dashboard

import (
	"os"
	"path/filepath"
	"testing"
)

func TestSavedGiftReceiptRequiresExplicitVerifiedCredit(t *testing.T) {
	for _, tc := range []struct {
		body string
		ok   bool
	}{
		{`{"stage":"gift-card-returned","verified":true,"result":{"state":"credited","credit_minor":100,"balance_minor":100}}`, true},
		{`{"stage":"gift-card-returned","result":{"state":"credited"}}`, false},
		{`{"stage":"gift-card-returned","verified":true,"result":{"state":"unknown"}}`, false},
		{`{"stage":"started"}`, false},
	} {
		folder := t.TempDir()
		os.WriteFile(filepath.Join(folder, "redeem-1.jsonl"), []byte(tc.body), 0600)
		if (savedGiftReceipt(folder) != nil) != tc.ok {
			t.Fatal("unconfirmed redemption accepted")
		}
	}
}
