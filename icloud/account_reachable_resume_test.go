package icloud

import (
	"encoding/json"
	"testing"
)

func TestReachableChallengeSurvivesOnlyMatchingAccount(t *testing.T) {
	dir := t.TempDir()
	client, err := NewAppleAccountClientWithStore(dir, "owner@example.test")
	if err != nil {
		t.Fatal(err)
	}
	client.apiBase, client.apiKey = "https://appleid.apple.com", "fixture"
	client.pendingEmail, client.pendingVerify = "target@example.test", json.RawMessage(`"challenge-fixture"`)
	if err = client.saveSession(); err != nil {
		t.Fatal(err)
	}
	restored, err := NewAppleAccountClientWithStore(dir, "owner@example.test")
	if err != nil || restored.PendingReachableEmail() != client.pendingEmail || string(restored.pendingVerify) != string(client.pendingVerify) {
		t.Fatal("lost pending challenge")
	}
	unrelated, err := NewAppleAccountClientWithStore(dir, "other@example.test")
	if err != nil || unrelated.PendingReachableEmail() != "" {
		t.Fatal("challenge crossed account identity")
	}
}
