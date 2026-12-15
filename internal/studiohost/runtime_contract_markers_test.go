package studiohost

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/DashDashGoApp/Dash-Go-Showcase-Studio/internal/fixtures"
)

// The native contract's browser-route markers must exist in the seeded scenario data on every
// calendar day of the year. The School fixture emits its summer-camp events only when the
// 12-week-past window still reaches a June-August Monday, so a summer-only marker passed in
// November and failed in mid-December.
func TestRuntimeContractCalendarMarkersAreSeasonIndependent(t *testing.T) {
	plan, err := loadNativeRuntimeContractPlan()
	if err != nil {
		t.Fatal(err)
	}
	dates := []time.Time{
		time.Date(2026, 12, 15, 9, 0, 0, 0, time.UTC),
		time.Date(2026, 7, 15, 9, 0, 0, 0, time.UTC),
		time.Date(2026, 3, 1, 9, 0, 0, 0, time.UTC),
		time.Date(2026, 10, 1, 9, 0, 0, 0, time.UTC),
		time.Date(2026, 6, 1, 9, 0, 0, 0, time.UTC),
	}
	for _, now := range dates {
		root := t.TempDir()
		data := filepath.Join(root, "data")
		home := filepath.Join(root, "home")
		if err := fixtures.SeedForLocation(data, home, "everyday-household", "chicago", now); err != nil {
			t.Fatalf("seed %s: %v", now.Format("2006-01-02"), err)
		}
		for _, route := range plan.BrowserRoutes {
			if !strings.HasPrefix(route.Path, "/calendars/") || !strings.HasSuffix(route.Path, ".ics") {
				continue
			}
			body, err := os.ReadFile(filepath.Join(data, filepath.FromSlash(strings.TrimPrefix(route.Path, "/"))))
			if err != nil {
				t.Fatalf("%s %s: %v", now.Format("2006-01-02"), route.Path, err)
			}
			if !strings.Contains(string(body), route.Contains) {
				t.Errorf("%s: %s does not contain the contract marker %q", now.Format("2006-01-02"), route.Path, route.Contains)
			}
		}
	}
}
