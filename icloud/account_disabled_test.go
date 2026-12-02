package icloud

import (
	"errors"
	"net/http"
	"testing"
)

func TestStoreDisabledEvidenceIsExplicit(t *testing.T) {
	for _, message := range []string{"Your account is disabled.", "Your account has been disabled in the App Store and iTunes."} {
		_, err := decodeStoreLogin([]byte(`<plist><dict><key>customerMessage</key><string>`+message+`</string></dict></plist>`), 200, http.Header{})
		var failure *StorageError
		if !errors.As(err, &failure) || !failure.AccountDisabled() {
			t.Fatal("explicit store disable lost")
		}
	}
	_, err := decodeStoreLogin([]byte(`<plist><dict><key>customerMessage</key><string>Authentication failed</string></dict></plist>`), 401, http.Header{})
	var failure *StorageError
	if errors.As(err, &failure) && failure.AccountDisabled() {
		t.Fatal("401 classified as disable")
	}
}
