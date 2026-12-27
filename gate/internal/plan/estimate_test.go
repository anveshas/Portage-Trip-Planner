package plan

import (
	"context"
	"strings"
	"testing"
	"time"

	"portage/gate/internal/catalog"
	"portage/gate/internal/places"
)

func build(t *testing.T, req Request) Result {
	t.Helper()
	result, err := Build(context.Background(), catalog.Load(), nil, req)
	if err != nil {
		t.Fatalf("build %+v: %v", req, err)
	}
	return result
}

func trip(origin string, budget int, stops ...Stop) Request {
	return Request{Origin: origin, StartDate: "2026-12-10", Travelers: 2, Budget: budget, Stops: stops}
}

func TestEstimatePricingRules(t *testing.T) {
	cases := []struct {
		name      string
		got, want int
	}{
		{"round half up to ₹10", roundTo10(1045), 1050},
		{"round down to ₹10", roundTo10(1044), 1040},
		{"bus 100 km: 130 road km × ₹1.60", busFare(100), 210},
		{"bus minimum fare", busFare(50), 200},
		{"bus 500 km", busFare(500), 1040},
		{"bus 100 km takes 130/45 h + 30 min, rounded up to 5", busMinutes(100), 205},
		{"flight 1000 km: ₹2,200 + ₹4,200", flightFare(1000), 6400},
		{"flight 1000 km: 60 + 86 min, rounded up to 5", flightMinutes(1000), 150},
		{"train minimum", trainFare(100), 150},
		{"train 1000 km: 1250 rail km × ₹1.20", trainFare(1000), 1500},
		{"metro hotel", tierFor(5000000).nightly, 4000},
		{"large city hotel", tierFor(1000000).nightly, 3000},
		{"city hotel", tierFor(999999).nightly, 2200},
		{"city hotel lower edge", tierFor(300000).nightly, 2200},
		{"town hotel", tierFor(299999).nightly, 1600},
		{"comfort tier", comfortNightly(2200), 3850},
	}
	for _, c := range cases {
		if c.got != c.want {
			t.Errorf("%s: got %d, want %d", c.name, c.got, c.want)
		}
	}
	mainland := places.Place{Airport: "AAA"}
	island := places.Place{StateCode: "01", Airport: "IXZ"}
	noAirport := places.Place{}
	if !busAllowed(mainland, mainland, 500) || busAllowed(mainland, mainland, 501) {
		t.Error("bus limit is 650 road km (500 straight km)")
	}
	if busAllowed(island, mainland, 100) {
		t.Error("no road estimate to an island territory")
	}
	if !flightAllowed(mainland, places.Place{Airport: "BBB"}, 250) || flightAllowed(mainland, places.Place{Airport: "BBB"}, 249) {
		t.Error("flights need 250 km")
	}
	if flightAllowed(mainland, noAirport, 900) || flightAllowed(mainland, mainland, 900) {
		t.Error("flights need two different airports")
	}
}

func TestSampleTripsNeverUseEstimates(t *testing.T) {
	result := buildDemo(t)
	if result.Total != 50540 {
		t.Fatalf("default trip total %d", result.Total)
	}
	for _, leg := range result.Legs {
		if leg.Source != "sample" || strings.HasPrefix(leg.ID, "EST-") {
			t.Errorf("sample trip used %s %s", leg.ID, leg.Source)
		}
	}
	for _, stay := range result.Stays {
		if stay.Source != "sample" {
			t.Errorf("sample trip used %s %s", stay.Name, stay.Source)
		}
	}
	for _, alt := range result.Alternatives {
		if alt.Source == "estimated" || strings.Contains(alt.Label, "estimate") {
			t.Errorf("sample trip listed estimate %+v", alt)
		}
	}
	if strings.Contains(result.FareNotice, "estimated") {
		t.Errorf("fare notice mentions estimates: %s", result.FareNotice)
	}
	if !strings.Contains(result.Rules.Estimates, "never quotes") {
		t.Errorf("rules should describe estimates: %q", result.Rules.Estimates)
	}
	names := build(t, trip("Delhi", 80000, Stop{"Jaipur", 2}, Stop{"Bombay", 2}))
	if names.Total != 50540 || names.Route != result.Route {
		t.Fatalf("the same trip by name: %d %s", names.Total, names.Route)
	}
}

func TestMixedTripLabelsEveryEstimate(t *testing.T) {
	result := build(t, trip("Delhi", 80000, Stop{"Udaipur, Rajasthan", 2}, Stop{"Bombay", 2}))
	if !result.Valid || !result.Booked || !result.FitsBudget {
		t.Fatalf("not a valid plan: %+v", result.Issues)
	}
	if result.Route != "Delhi → Udaipur, Rajasthan → Mumbai → Delhi" {
		t.Fatalf("route %s", result.Route)
	}
	first := result.Legs[0]
	if first.Source != "estimated" || first.DataStatus != "estimated" || first.Carrier != "Illustrative flight estimate" ||
		!strings.HasPrefix(first.ID, "EST-") || first.Provider != "Portage estimate model" ||
		!strings.Contains(first.Quote, "no airline, route, timetable or fare was checked") ||
		!strings.Contains(first.Why, "has not checked that any airline flies this route") || first.ExpiresAt != "" {
		t.Errorf("estimated leg is not labelled: %+v", first)
	}
	if last := result.Legs[len(result.Legs)-1]; last.ID != "6E880" || last.Source != "sample" {
		t.Errorf("Mumbai to Delhi should stay the sample flight, got %s %s", last.ID, last.Source)
	}
	udaipur, mumbai := result.Stays[0], result.Stays[1]
	if udaipur.Source != "estimated" || udaipur.Name != "Illustrative hotel estimate in Udaipur" || udaipur.Nightly != 2200 ||
		udaipur.RoomTotal != 4400 || udaipur.Tax != 528 || !strings.Contains(udaipur.Quote, "not a real hotel") {
		t.Errorf("estimated stay: %+v", udaipur)
	}
	if mumbai.Name != "Bandra Rooms" || mumbai.Source != "sample" {
		t.Errorf("Mumbai should keep the sample hotel: %+v", mumbai)
	}
	if !strings.Contains(result.FareNotice, "not available services and cannot be booked") {
		t.Errorf("fare notice: %s", result.FareNotice)
	}
	var train, comfort, slot bool
	for _, alt := range result.Alternatives {
		train = train || (alt.Source == "manual" && strings.Contains(alt.Label, "(estimate)"))
		comfort = comfort || (alt.Label == "Illustrative comfort hotel estimate in Udaipur, Rajasthan" && alt.PerPerson == 3850)
		slot = slot || alt.Reason == "the same illustrative estimate at another placeholder time, not a real departure"
	}
	if !train || !comfort || !slot {
		t.Errorf("alternatives missing train=%v comfort=%v slot=%v: %+v", train, comfort, slot, result.Alternatives)
	}
	for _, line := range result.Lines {
		if line.Kind == "meals" && line.Provider != "Portage cost rules" {
			t.Errorf("meals keep the cost rules label: %+v", line)
		}
		if line.Source == "manual" && line.Counted {
			t.Errorf("manual line counted: %+v", line)
		}
	}
}

func TestEstimatedHopsAreDeterministic(t *testing.T) {
	req := trip("Kolkata", 80000, Stop{"Darjeeling", 2}, Stop{"Gangtok", 2})
	first, second := build(t, req), build(t, req)
	if first.Total != second.Total || len(first.Legs) != len(second.Legs) {
		t.Fatalf("totals differ: %d %d", first.Total, second.Total)
	}
	other := req
	other.StartDate = "2027-01-20"
	if build(t, other).Total != first.Total {
		t.Error("estimates should not change with the date")
	}
	for _, leg := range first.Legs {
		depart, _ := time.Parse(time.RFC3339, leg.Depart)
		arrive, _ := time.Parse(time.RFC3339, leg.Arrive)
		if !arrive.After(depart) || arrive.Format("2006-01-02") != depart.Format("2006-01-02") {
			t.Errorf("leg %s does not arrive the same day: %s %s", leg.ID, leg.Depart, leg.Arrive)
		}
	}
}

func TestLongTripsAndIslands(t *testing.T) {
	five := build(t, trip("DEL", 120000, Stop{"Agra", 1}, Stop{"Jaipur", 1}, Stop{"Udaipur", 2}, Stop{"Ahmedabad", 1}, Stop{"Mumbai", 2}))
	if !five.Valid || !five.FitsBudget || len(five.Stays) != 5 || len(five.Legs) < 6 {
		t.Fatalf("five-city trip: valid=%v fits=%v stays=%d legs=%d", five.Valid, five.FitsBudget, len(five.Stays), len(five.Legs))
	}
	if five.Stays[1].Name != "Station Inn" || five.Stays[4].Name != "Bandra Rooms" {
		t.Errorf("sample cities keep sample hotels: %s %s", five.Stays[1].Name, five.Stays[4].Name)
	}
	blair := build(t, trip("Chennai", 80000, Stop{"Port Blair", 3}))
	if !blair.Valid || blair.Legs[0].Mode != "flight" {
		t.Errorf("Port Blair needs a flight: %+v", blair.Legs)
	}
	missed := build(t, trip("Port Blair", 80000, Stop{"Diglipur", 2}))
	if missed.Booked || missed.Recovery == nil || missed.Recovery.Suggestions[0].Label != "Another city" ||
		!strings.Contains(missed.Adjustment, "no same-day flight or bus") {
		t.Errorf("island without an airport should be explained: %+v", missed.Recovery)
	}
}

func TestOverBudgetSearchForLongerTrips(t *testing.T) {
	// The five cities at one night each cost ₹49,585. Under ₹22,000 the best
	// two-city version, Agra and Jaipur at ₹21,444, beats any single city.
	req := trip("DEL", 22000, Stop{"Agra", 1}, Stop{"Jaipur", 1}, Stop{"Udaipur", 1}, Stop{"Ahmedabad", 1}, Stop{"Mumbai", 1})
	result := build(t, req)
	if !result.Adjusted || !result.FitsBudget || !result.Valid || result.RequestedTotal != 49585 {
		t.Fatalf("no fitting plan: %d %s", result.Total, result.Adjustment)
	}
	if result.Total != 21444 || result.Route != "Delhi → Agra, Uttar Pradesh → Jaipur → Delhi" {
		t.Errorf("best fit %d %s", result.Total, result.Route)
	}
	resolved, err := resolveRequest(req)
	if err != nil {
		t.Fatal(err)
	}
	shapes := longerTripShapes(resolved)
	if len(shapes) != 31 {
		t.Errorf("five one-night stops give 31 choices of cities, got %d", len(shapes))
	}
	for _, shape := range shapes {
		if err := checkRequest(shape); err != nil {
			t.Errorf("shape %s breaks the rules: %v", shapeLabel(shape.Stops), err)
		}
	}
	longer, _ := resolveRequest(trip("DEL", 1000, Stop{"Agra", 2}, Stop{"Jaipur", 1}, Stop{"Udaipur", 2}, Stop{"Ahmedabad", 1}, Stop{"Mumbai", 1}))
	if n := len(longerTripShapes(longer)); n > 70 {
		t.Errorf("search size %d", n)
	}
	cheap := build(t, trip("DEL", 3000, Stop{"Agra", 1}, Stop{"Jaipur", 1}, Stop{"Udaipur", 1}))
	if cheap.FitsBudget || !strings.HasPrefix(cheap.Adjustment, "No version of this trip fits ₹3000") {
		t.Errorf("tiny budget: %s", cheap.Adjustment)
	}
	// Dropping the middle city must not leave the same city twice in a row.
	repeat, _ := resolveRequest(trip("DEL", 1000, Stop{"Agra", 1}, Stop{"Jaipur", 1}, Stop{"Agra", 1}))
	for _, shape := range longerTripShapes(repeat) {
		for i := 1; i < len(shape.Stops); i++ {
			if shape.Stops[i].City == shape.Stops[i-1].City {
				t.Errorf("shape repeats a city: %s", shapeLabel(shape.Stops))
			}
		}
	}
}

func TestInvalidItineraries(t *testing.T) {
	cases := map[string]struct {
		req  Request
		want string
	}{
		"six cities":      {trip("DEL", 90000, Stop{"Agra", 1}, Stop{"JAI", 1}, Stop{"Udaipur", 1}, Stop{"Ahmedabad", 1}, Stop{"BOM", 1}, Stop{"Pune", 1}), "plan one to 5 cities"},
		"no cities":       {trip("DEL", 90000), "plan one to 5 cities"},
		"repeat in a row": {trip("DEL", 90000, Stop{"Agra", 1}, Stop{"Agra", 1}), "each city has to be different from the one before it"},
		"same as start":   {trip("DEL", 90000, Stop{"Delhi", 2}), "each city has to be different from the one before it"},
		"ends at start":   {trip("DEL", 90000, Stop{"Agra", 1}, Stop{"Delhi", 1}), "the last city can't also be the starting city, Delhi: every trip already ends with the ride back there. Leave Delhi out as the last city and the plan is Delhi → Agra, Uttar Pradesh → Delhi"},
		"eight nights":    {trip("DEL", 90000, Stop{"Agra", 4}, Stop{"JAI", 2}, Stop{"Udaipur", 2}), "trips must be 7 nights or shorter"},
		"five nights":     {trip("DEL", 90000, Stop{"Agra", 5}), "each stay must be 1 to 4 nights"},
		"unknown":         {trip("DEL", 90000, Stop{"Atlantis", 2}), "unknown city Atlantis"},
		"unknown origin":  {trip("Gotham", 90000, Stop{"JAI", 2}), "unknown city Gotham"},
		"unknown code":    {trip("DEL", 90000, Stop{"PAR", 2}), "unknown city PAR"},
		"ambiguous":       {trip("DEL", 90000, Stop{"Manali", 2}), "several places are called Manali"},
		"a state":         {trip("DEL", 90000, Stop{"Kerala", 2}), "Kerala is a state, not a city"},
		"a territory":     {trip("DEL", 90000, Stop{"Ladakh", 2}), "Ladakh is a union territory, not a city"},
	}
	for name, c := range cases {
		_, err := Build(context.Background(), catalog.Load(), nil, c.req)
		if err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%s: got %v, want %q", name, err, c.want)
		}
	}
	if _, err := Build(context.Background(), catalog.Load(), nil, trip("DEL", 90000, Stop{"Manali, Himachal Pradesh", 2})); err != nil {
		t.Errorf("Manali with its state should resolve: %v", err)
	}
}

func TestViaCandidates(t *testing.T) {
	if got := strings.Join(viaCandidates("DEL", "GOI"), ","); got != "BOM,JAI" {
		t.Errorf("sample pairs connect only through sample cities, got %s", got)
	}
	got := viaCandidates("IN-1259385", "IN-1253986") // Port Blair to Udaipur
	if len(got) != len(cityNames)+hubCount {
		t.Errorf("hubs: %v", got)
	}
	again := viaCandidates("IN-1259385", "IN-1253986")
	if strings.Join(got, ",") != strings.Join(again, ",") {
		t.Error("hubs should be deterministic")
	}
}

func TestRoundTripsStillWork(t *testing.T) {
	// A round trip lists only the places stayed in; the ride home is added.
	agra := build(t, trip("DEL", 80000, Stop{"Agra", 2}))
	if !agra.Booked || !agra.Valid || agra.Route != "Delhi → Agra, Uttar Pradesh → Delhi" || len(agra.Legs) != 2 {
		t.Fatalf("Delhi → Agra → Delhi: %s %v", agra.Route, agra.Issues)
	}
	jaipur := build(t, trip("DEL", 80000, Stop{"JAI", 2}))
	if jaipur.Total != 18935 || jaipur.Legs[0].ID != "RB101" {
		t.Errorf("sample round trip changed: %d %s", jaipur.Total, jaipur.Legs[0].ID)
	}
	// Passing back through the starting city mid-trip is allowed.
	via := build(t, trip("DEL", 80000, Stop{"Agra", 1}, Stop{"Delhi", 1}, Stop{"JAI", 2}))
	if !via.Valid || via.Route != "Delhi → Agra, Uttar Pradesh → Delhi → Jaipur → Delhi" || via.Stays[1].Name != "Illustrative hotel estimate in Delhi" {
		t.Errorf("mid-trip return: %s %v", via.Route, via.Issues)
	}
	// Ending in the starting city would price a ride from Delhi to Delhi.
	_, err := Build(context.Background(), catalog.Load(), nil, trip("DEL", 80000, Stop{"JAI", 2}, Stop{"DEL", 2}))
	if err == nil || !strings.Contains(err.Error(), "the plan is Delhi → Jaipur → Delhi") {
		t.Errorf("ending at the start: %v", err)
	}
}

func TestEstimatedRidesNeverClaimToExist(t *testing.T) {
	trips := []Request{
		trip("Delhi", 80000, Stop{"Udaipur, Rajasthan", 2}, Stop{"Bombay", 2}),
		trip("Kolkata", 80000, Stop{"Darjeeling", 2}, Stop{"Gangtok", 2}),
		trip("Chennai", 80000, Stop{"Port Blair", 3}),
	}
	for _, req := range trips {
		result := build(t, req)
		estimated := 0
		for _, leg := range result.Legs {
			if leg.Source != "estimated" {
				continue
			}
			estimated++
			if !strings.HasPrefix(leg.Carrier, "Illustrative ") || !strings.Contains(leg.Quote, "cannot be booked") ||
				!strings.Contains(leg.Why, "Portage has not checked") || !strings.Contains(leg.Why, "placeholders") {
				t.Errorf("%s: estimated leg reads like a real service: %+v", result.Route, leg)
			}
			if leg.Mode == "flight" && !strings.Contains(leg.Quote, "no airline, route, timetable or fare was checked") {
				t.Errorf("flight quote %q", leg.Quote)
			}
			if leg.Mode == "bus" && !strings.Contains(leg.Quote, "placeholder times, not a timetable") {
				t.Errorf("bus quote %q", leg.Quote)
			}
		}
		if estimated == 0 {
			t.Fatalf("%s has no estimated legs", result.Route)
		}
		for _, step := range result.Steps {
			if step.Agent == "transport" && strings.Contains(step.Action, "Illustrative") {
				t.Errorf("step names an estimate as a choice: %q", step.Action)
			}
			if step.Agent == "transport" && strings.Contains(step.Action, "illustrative") && !strings.HasSuffix(step.Action, "(not a real service)") {
				t.Errorf("step %q", step.Action)
			}
		}
		if !strings.Contains(result.FareNotice, "Portage has not checked that any such flight, bus, route or hotel exists") ||
			!strings.Contains(result.Rules.Estimates, "an airport nearby does not mean any airline flies the route") {
			t.Errorf("notice or rules do not explain estimates: %s | %s", result.FareNotice, result.Rules.Estimates)
		}
	}
}

// TestPricingRecomputesIndependently rebuilds every amount of mixed sample and
// estimated trips from first principles and compares it with the plan.
func TestPricingRecomputesIndependently(t *testing.T) {
	trips := []Request{
		trip("Delhi", 200000, Stop{"Udaipur, Rajasthan", 2}, Stop{"Bombay", 2}),
		trip("DEL", 200000, Stop{"Agra", 1}, Stop{"JAI", 1}, Stop{"Udaipur", 2}, Stop{"Ahmedabad", 1}, Stop{"BOM", 2}),
		trip("Kochi", 200000, Stop{"Leh", 2}, Stop{"Goa", 1}),
		trip("Chennai", 200000, Stop{"Port Blair", 3}),
		trip("DEL", 22000, Stop{"Agra", 1}, Stop{"Jaipur", 1}, Stop{"Udaipur", 1}, Stop{"Ahmedabad", 1}, Stop{"Mumbai", 1}),
	}
	for _, base := range trips {
		for travelers := 1; travelers <= 4; travelers++ {
			req := base
			req.Travelers = travelers
			result := build(t, req)
			if !result.Booked {
				t.Fatalf("%s not booked", result.Route)
			}
			rooms := (travelers + 1) / 2
			want := map[string]int{}
			nights := 0
			for _, leg := range result.Legs {
				if leg.Total != leg.PerPerson*travelers {
					t.Errorf("%s: leg %s total %d, want %d × %d", result.Route, leg.ID, leg.Total, leg.PerPerson, travelers)
				}
				want["transport"] += leg.Total
			}
			for _, stay := range result.Stays {
				nights += stay.Nights
				rate := 12
				if stay.Nightly > 7500 {
					rate = 18
				}
				if stay.Rooms != rooms || stay.RoomTotal != stay.Nightly*stay.Nights*rooms || stay.TaxRate != rate ||
					stay.Tax != (stay.RoomTotal*rate+50)/100 {
					t.Errorf("%s: stay %+v", result.Route, stay)
				}
				want["hotel"] += stay.RoomTotal
				want["tax"] += stay.Tax
			}
			want["meals"] = 700 * travelers * nights
			want["local"] = 500 * travelers * len(result.Stays)
			subtotal := 0
			for _, amount := range want {
				subtotal += amount
			}
			want["contingency"] = (subtotal*8 + 50) / 100
			got := map[string]int{}
			counted := 0
			for _, line := range result.Lines {
				if !line.Counted {
					if line.Source != "manual" {
						t.Errorf("uncounted line %+v", line)
					}
					continue
				}
				counted += line.Amount
				switch line.Kind {
				case "flight", "bus":
					got["transport"] += line.Amount
				default:
					got[line.Kind] += line.Amount
				}
			}
			for kind, amount := range want {
				if got[kind] != amount {
					t.Errorf("%s, %d travelers: %s %d, want %d", result.Route, travelers, kind, got[kind], amount)
				}
			}
			if counted != result.Total || result.Total != subtotal+want["contingency"] {
				t.Errorf("%s, %d travelers: total %d, lines %d, recomputed %d", result.Route, travelers, result.Total, counted, subtotal+want["contingency"])
			}
			if result.FitsBudget != (result.Total <= req.Budget) {
				t.Errorf("fits_budget wrong for %d of %d", result.Total, req.Budget)
			}
			// The ride home is the last leg, once, from the last stay city to the origin.
			last, home := result.Legs[len(result.Legs)-1], result.Stays[len(result.Stays)-1]
			if last.To != result.OriginCode || last.Date != home.CheckOut {
				t.Errorf("%s: ride home %s→%s on %s, checkout %s", result.Route, last.From, last.To, last.Date, home.CheckOut)
			}
			for _, alt := range result.Alternatives {
				for _, line := range result.Lines {
					if line.Counted && line.Label == alt.Label {
						t.Errorf("an alternative is also counted: %s", alt.Label)
					}
				}
			}
		}
	}
}

func TestEstimateKeysAreNeverShownAsServiceNumbers(t *testing.T) {
	result := build(t, trip("Delhi", 80000, Stop{"Udaipur, Rajasthan", 2}, Stop{"Bombay", 2}))
	placeholder := 0
	for _, alt := range result.Alternatives {
		if strings.Contains(alt.Label, "EST-") {
			t.Errorf("alternative shows an estimate key: %q", alt.Label)
		}
		if strings.HasPrefix(alt.Label, "Illustrative flight estimate at placeholder time ") {
			placeholder++
		}
	}
	for _, line := range result.Lines {
		if strings.Contains(line.Label, "EST-") {
			t.Errorf("line shows an estimate key: %q", line.Label)
		}
	}
	for _, step := range result.Steps {
		if strings.Contains(step.Action, "EST-") || strings.Contains(step.Detail, "EST-") {
			t.Errorf("step shows an estimate key: %+v", step)
		}
	}
	if placeholder == 0 {
		t.Error("other placeholder departures should be listed by time")
	}
}
