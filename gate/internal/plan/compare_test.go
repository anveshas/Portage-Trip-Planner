package plan

import (
	"slices"
	"testing"
)

func wanted() Request {
	return Request{
		Origin: "DEL", StartDate: "2026-12-10", Travelers: 2, Budget: 40000,
		Stops: []Stop{{City: "Jaipur", Nights: 2}, {City: "GOI", Nights: 2}},
	}
}

// pricedAs is a booked plan for the given stays.
func pricedAs(stops ...Stop) Result {
	result := Result{Booked: true, Total: 50000, Budget: 40000, OriginCode: "DEL", Travelers: 2}
	for _, stop := range stops {
		result.Stays = append(result.Stays, Stay{City: stop.City, Nights: stop.Nights, CheckIn: "2026-12-10"})
	}
	return result
}

func jai(nights int) Stop { return Stop{City: "JAI", Nights: nights} }
func goi(nights int) Stop { return Stop{City: "GOI", Nights: nights} }
func bom(nights int) Stop { return Stop{City: "BOM", Nights: nights} }

func changedFields(t *testing.T, want Request, got Result) []string {
	t.Helper()
	comparison, err := Compare(want, got, nil)
	if err != nil {
		t.Fatal(err)
	}
	fields := []string{}
	for _, change := range comparison.Changes {
		fields = append(fields, change.Field)
	}
	return fields
}

func TestCompareNamesEveryChangedRequirement(t *testing.T) {
	cases := map[string]struct {
		got    Result
		fields []string
	}{
		"nothing":             {pricedAs(jai(2), goi(2)), []string{}},
		"order":               {pricedAs(goi(2), jai(2)), []string{"city_order"}},
		"nights moved":        {pricedAs(jai(3), goi(1)), []string{"nights_per_city"}},
		"shorter":             {pricedAs(jai(2), goi(1)), []string{"total_nights", "nights_per_city"}},
		"city dropped":        {pricedAs(jai(2)), []string{"destinations", "total_nights", "nights_per_city"}},
		"city and nights":     {pricedAs(jai(3), bom(1)), []string{"destinations", "nights_per_city"}},
		"reordered and moved": {pricedAs(goi(1), jai(3)), []string{"city_order", "nights_per_city"}},
		"reordered beside a new city": {pricedAs(goi(2), bom(1), jai(2)),
			[]string{"destinations", "city_order", "total_nights", "nights_per_city"}},
	}
	for name, test := range cases {
		if got := changedFields(t, wanted(), test.got); !slices.Equal(got, test.fields) {
			t.Errorf("%s: %v", name, got)
		}
	}
	others := map[string]func(*Result){
		"travelers":  func(r *Result) { r.Travelers = 1 },
		"budget":     func(r *Result) { r.Budget = 90000 },
		"start_date": func(r *Result) { r.Stays[0].CheckIn = "2026-12-11" },
		"origin":     func(r *Result) { r.OriginCode = "BOM" },
	}
	for field, change := range others {
		got := pricedAs(jai(2), goi(2))
		change(&got)
		if fields := changedFields(t, wanted(), got); !slices.Equal(fields, []string{field}) {
			t.Errorf("%s: %v", field, fields)
		}
	}
}

func TestCompareSaysWhetherACityWasAdded(t *testing.T) {
	for name, test := range map[string]struct {
		got  Result
		adds bool
	}{
		"the same":           {pricedAs(jai(2), goi(2)), false},
		"one dropped":        {pricedAs(jai(2)), false},
		"reordered":          {pricedAs(goi(2), jai(2)), false},
		"one swapped":        {pricedAs(jai(2), bom(2)), true},
		"one extra":          {pricedAs(jai(2), goi(2), bom(1)), true},
		"nothing asked kept": {pricedAs(bom(1)), true},
	} {
		comparison, err := Compare(wanted(), test.got, nil)
		if err != nil || comparison.AddsDestinations != test.adds {
			t.Errorf("%s: adds %v, err %v", name, comparison.AddsDestinations, err)
		}
	}
}

func TestCompareSeesNightsSwappedBetweenTwoVisits(t *testing.T) {
	want := wanted()
	want.Stops = []Stop{jai(1), goi(1), jai(3)}
	if got := changedFields(t, want, pricedAs(jai(3), goi(1), jai(1))); !slices.Equal(got, []string{"nights_per_city"}) {
		t.Fatalf("%v", got)
	}
}

func TestCompareWorksForARequestThePlannerWouldReject(t *testing.T) {
	want := wanted()
	want.Travelers = 6
	got := pricedAs(jai(2), goi(2))
	got.Travelers = 4
	if fields := changedFields(t, want, got); !slices.Equal(fields, []string{"travelers"}) {
		t.Fatalf("%v", fields)
	}
}

func TestCompareMoneyUsesTheRequiredBudget(t *testing.T) {
	got := pricedAs(jai(2), goi(2))
	got.Total, got.Budget = 45000, 90000
	baseline := pricedAs(jai(2), goi(2))
	comparison, err := Compare(wanted(), got, &baseline)
	if err != nil || comparison.Budget != 40000 || comparison.FitsBudget || comparison.OverBy != 5000 ||
		comparison.Saves != 5000 || comparison.CostsMore != 0 {
		t.Fatalf("%+v %v", comparison, err)
	}
	got.Total = 52000
	comparison, _ = Compare(wanted(), got, &baseline)
	if comparison.Saves != 0 || comparison.CostsMore != 2000 {
		t.Fatalf("%+v", comparison)
	}
	unbooked := Result{Total: 60000}
	comparison, _ = Compare(wanted(), got, &unbooked)
	if comparison.Saves != 0 || comparison.CostsMore != 0 {
		t.Fatalf("an unbooked baseline has no total: %+v", comparison)
	}
}

func TestCompareRefusesWhatItCannotJudge(t *testing.T) {
	for _, bad := range []Result{{}, {Booked: true, Total: 1}, {Total: 1, Stays: []Stay{{}}}} {
		if _, err := Compare(wanted(), bad, nil); err == nil {
			t.Errorf("accepted %+v", bad)
		}
	}
	unknown := wanted()
	unknown.Stops = []Stop{{City: "Atlantis", Nights: 1}}
	for _, want := range []Request{{}, unknown} {
		if _, err := Compare(want, pricedAs(jai(2)), nil); err == nil {
			t.Errorf("accepted %+v", want)
		}
	}
}
