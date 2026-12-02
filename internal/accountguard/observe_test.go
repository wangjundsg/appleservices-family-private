package accountguard

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"testing"
)

type disabledError bool

func (e disabledError) Error() string         { return "private upstream response" }
func (e disabledError) AccountDisabled() bool { return bool(e) }

func TestObserveOnlyExplicitDisableAndPreservesProtection(t *testing.T) {
	dir := t.TempDir()
	for _, err := range []error{nil, errors.New("HTTP 401"), errors.New("timeout"), disabledError(false)} {
		if Observe(dir, err) != nil || Check(dir) != nil {
			t.Fatal("ordinary failure disabled account")
		}
	}
	if err := Observe(dir, fmt.Errorf("wrapped: %w", disabledError(true))); err != nil {
		t.Fatal(err)
	}
	if Check(dir) == nil {
		t.Fatal("explicit disable not persisted")
	}
	first, _ := os.ReadFile(filepath.Join(dir, FileName))
	if err := Observe(dir, disabledError(true)); err != nil {
		t.Fatal(err)
	}
	after, _ := os.ReadFile(filepath.Join(dir, FileName))
	if string(first) != string(after) {
		t.Fatal("original receipt replaced")
	}
	if err := Release(dir, true); err != nil {
		t.Fatal(err)
	}
	if err := Observe(dir, disabledError(true)); err != nil || Check(dir) == nil {
		t.Fatal("new disable ignored after release")
	}
}
