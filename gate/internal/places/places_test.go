package places

import (
	"errors"
	"math"
	"strings"
	"testing"
)

func TestDataLoadsWithEveryStateAndUnionTerritory(t *testing.T) {
	ix := Default()
	if len(ix.Places) < 5000 {
		t.Fatalf("only %d places", len(ix.Places))
	}
	kinds := map[string]int{}
	for _, s := range ix.States {
		kinds[s.Kind]++
	}
	if kinds["state"] != 28 || kinds["union_territory"] != 8 {
		t.Fatalf("states and union territories: %v", kinds)
	}
	for _, name := range []string{"Ladakh", "Andaman and Nicobar Islands", "Dadra and Nagar Haveli and Daman and Diu", "Telangana", "Lakshadweep"} {
		if _, ok := ix.byState[Fold(name)]; !ok {
			t.Errorf("missing %s", name)
		}
	}
	if !strings.Contains(ix.Source, "GeoNames") || !strings.Contains(ix.Source, "CC BY 4.0") {
		t.Errorf("source line %q does not credit GeoNames", ix.Source)
	}
}

func TestSampleCitiesKeepTheirCodesAndNames(t *testing.T) {
	ix := Default()
	for code, name := range map[string]string{"DEL": "Delhi", "JAI": "Jaipur", "BOM": "Mumbai", "GOI": "Goa"} {
		p, ok := ix.Lookup(code)
		if !ok || p.Name != name || p.Airport != code {
			t.Errorf("%s: %+v", code, p)
		}
	}
	if p, _ := ix.Lookup("del"); p.Code != "DEL" {
		t.Error("lookup should ignore case")
	}
}

func TestResolveNamesLabelsAndAlternativeSpellings(t *testing.T) {
	ix := Default()
	cases := map[string]string{
		"Delhi": "DEL", "jaipur": "JAI", "Bombay": "BOM", "Goa": "GOI", "Panaji": "GOI", "Panjim": "GOI",
		"Bangalore": "Bengaluru, Karnataka", "Bengaluru": "Bengaluru, Karnataka", "Madras": "Chennai, Tamil Nadu",
		"Calcutta": "Kolkata, West Bengal", "Gurgaon": "Gurugram, Haryana", "Benares": "Varanasi, Uttar Pradesh",
		"Pondicherry": "Puducherry, Puducherry", "Trivandrum": "Thiruvananthapuram, Kerala", "Cochin": "Kochi, Kerala",
		"Allahabad": "Prayagraj, Uttar Pradesh", "Vizag": "Visakhapatnam, Andhra Pradesh", "Simla": "Shimla, Himachal Pradesh",
		"Thāne": "Thane, Maharashtra", "  udaipur, rajasthan ": "Udaipur, Rajasthan", "Leh": "Leh, Ladakh",
		"Port Blair": "Port Blair, Andaman and Nicobar Islands", "Sri Vijaya Puram": "Port Blair, Andaman and Nicobar Islands",
		"Aurangabad, Bihar": "Aurangabad, Bihar", "Udaipur, Tripura": "Udaipur, Tripura",
		"Udaipur (Jhunjhunu District), Rajasthan": "Udaipur (Jhunjhunu District), Rajasthan",
		"Kochi, Kerala": "Kochi, Kerala", "Pune, Maharashtra": "Pune, Maharashtra", "Poona, Maharashtra": "Pune, Maharashtra",
	}
	for text, want := range cases {
		p, err := ix.Resolve(text)
		if err != nil {
			t.Errorf("%q: %v", text, err)
			continue
		}
		if p.Code != want && p.Label != want {
			t.Errorf("%q resolved to %s (%s), want %s", text, p.Label, p.Code, want)
		}
	}
	if p, _ := ix.Resolve("IN-1253986"); p.Label != "Udaipur, Rajasthan" {
		t.Errorf("code lookup: %s", p.Label)
	}
}

func TestResolveAmbiguityUnknownAndStates(t *testing.T) {
	ix := Default()
	// A far larger place wins a bare name; the smaller one needs its state.
	if p, err := ix.Resolve("Aurangabad"); err != nil || p.State != "Maharashtra" {
		t.Fatalf("Aurangabad: %v %v", p.Label, err)
	}
	// Two Manalis of similar size: ask.
	_, err := ix.Resolve("Manali")
	var re *ResolveError
	if !errors.As(err, &re) || len(re.Matches) < 2 || !strings.Contains(err.Error(), "several places are called Manali") {
		t.Fatalf("Manali: %v", err)
	}
	for _, text := range []string{"Atlantis", "", "   ", "Udaipur, Kerala", "Mumbai, Atlantis"} {
		if _, err := ix.Resolve(text); err == nil || !strings.HasPrefix(err.Error(), "unknown city") {
			t.Errorf("%q: %v", text, err)
		}
	}
	_, err = ix.Resolve("Kerala")
	if err == nil || !strings.Contains(err.Error(), "Kerala is a state, not a city") {
		t.Errorf("Kerala: %v", err)
	}
	_, err = ix.Resolve("Ladakh")
	if err == nil || !strings.Contains(err.Error(), "union territory") {
		t.Errorf("Ladakh: %v", err)
	}
}

func TestLabelsAreUnique(t *testing.T) {
	seen := map[string]bool{}
	for _, p := range Default().Places {
		key := Fold(p.Label)
		if seen[key] {
			t.Fatalf("duplicate label %s", p.Label)
		}
		seen[key] = true
		if !strings.HasSuffix(p.Label, ", "+p.State) {
			t.Fatalf("label %q does not end with the state %q", p.Label, p.State)
		}
	}
}

func TestSearch(t *testing.T) {
	ix := Default()
	first := func(q string) string {
		got := ix.Search(q, 5)
		if len(got) == 0 {
			return ""
		}
		return got[0].Label
	}
	cases := map[string]string{
		"mum": "Mumbai, Maharashtra", "Bombay": "Mumbai, Maharashtra", "bangal": "Bengaluru, Karnataka",
		"udai": "Udaipur, Rajasthan", "goa": "Goa (Panaji), Goa", "Calc": "Kolkata, West Bengal", "leh": "Leh, Ladakh",
	}
	for q, want := range cases {
		if got := first(q); got != want {
			t.Errorf("search %q: first %q, want %q", q, got, want)
		}
	}
	if got := ix.Search("Bombay", 3); got[0].Matched != "Bombay" {
		t.Errorf("alias match not reported: %+v", got[0])
	}
	kerala := ix.Search("Kerala", 4)
	if len(kerala) != 4 {
		t.Fatalf("state search: %d", len(kerala))
	}
	for _, m := range kerala {
		if m.State != "Kerala" {
			t.Errorf("state search returned %s", m.Label)
		}
	}
	for _, q := range []string{"", "a", " ", "zzzzqq"} {
		if got := ix.Search(q, 5); len(got) != 0 {
			t.Errorf("search %q returned %d results", q, len(got))
		}
	}
	if got := ix.Search("ra", 7); len(got) != 7 {
		t.Errorf("limit not applied: %d", len(got))
	}
	if got := ix.Search("delhi", 0); len(got) != 0 {
		t.Error("limit 0 should return nothing")
	}
}

func TestDistance(t *testing.T) {
	ix := Default()
	get := func(code string) Place {
		p, ok := ix.Lookup(code)
		if !ok {
			t.Fatalf("missing %s", code)
		}
		return p
	}
	near := func(got, want, tolerance float64) bool { return math.Abs(got-want) <= tolerance }
	if d := DistanceKM(get("DEL"), get("BOM")); !near(d, 1150, 25) {
		t.Errorf("Delhi–Mumbai %.0f km", d)
	}
	if d := DistanceKM(get("DEL"), get("JAI")); !near(d, 240, 15) {
		t.Errorf("Delhi–Jaipur %.0f km", d)
	}
	if a, b := DistanceKM(get("JAI"), get("GOI")), DistanceKM(get("GOI"), get("JAI")); a != b {
		t.Errorf("not symmetric: %v %v", a, b)
	}
	if d := DistanceKM(get("BOM"), get("BOM")); d != 0 {
		t.Errorf("same place %v", d)
	}
	// Known coordinates: London to Paris is about 344 km.
	if d := Haversine(51.5074, -0.1278, 48.8566, 2.3522); !near(d, 344, 3) {
		t.Errorf("haversine check %.1f", d)
	}
}

func TestFold(t *testing.T) {
	for in, want := range map[string]string{
		"Thāne": "thane", "  New   Delhi ": "new delhi", "Ban'galore": "bangalore", "St. Thomas Mount": "st thomas mount",
		"Udaipur, Rajasthan": "udaipur rajasthan", "J&K": "j k",
	} {
		if got := Fold(in); got != want {
			t.Errorf("Fold(%q) = %q, want %q", in, got, want)
		}
	}
}
