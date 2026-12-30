package plan

import (
	"errors"
	"maps"
	"slices"
	"strconv"
	"strings"
)

// Change is one way a priced trip differs from what the traveller asked for.
type Change struct {
	Field string `json:"field"`
	From  string `json:"from"`
	To    string `json:"to"`
}

// Comparison sets a priced trip against the traveller's requirements.
type Comparison struct {
	Total int `json:"total"`
	// Budget, FitsBudget and OverBy use the required budget, whatever budget
	// the trip was priced with.
	Budget     int  `json:"budget"`
	FitsBudget bool `json:"fits_budget"`
	OverBy     int  `json:"over_by"`
	// Saves and CostsMore are measured against the baseline, the priced
	// request. Both are zero when there is none.
	Saves     int      `json:"saves"`
	CostsMore int      `json:"costs_more"`
	Changes   []Change `json:"changes"`
	// AddsDestinations is true when the trip visits a city that was not asked
	// for. Dropping one does not count.
	AddsDestinations bool `json:"adds_destinations"`
}

// Compare lists every requirement a booked plan changes. City names in want are
// resolved, but its limits are not checked: a request the planner cannot price,
// such as six travellers, must still show up as changed.
func Compare(want Request, got Result, baseline *Result) (Comparison, error) {
	if !got.Booked || len(got.Stays) == 0 || got.Total <= 0 {
		return Comparison{}, errors.New("only a booked plan can be compared")
	}
	if want.Budget <= 0 || len(want.Stops) == 0 {
		return Comparison{}, errors.New("requirements need a budget and at least one city")
	}
	want, err := resolveRequest(want)
	if err != nil {
		return Comparison{}, err
	}
	comparison := Comparison{
		Total:      got.Total,
		Budget:     want.Budget,
		FitsBudget: got.Total <= want.Budget,
		OverBy:     max(got.Total-want.Budget, 0),
		Changes:    []Change{},
	}
	if baseline != nil && baseline.Booked && baseline.Total > 0 {
		comparison.Saves = max(baseline.Total-got.Total, 0)
		comparison.CostsMore = max(got.Total-baseline.Total, 0)
	}
	add := func(field, from, to string) {
		comparison.Changes = append(comparison.Changes, Change{Field: field, From: from, To: to})
	}
	differs := func(field, from, to string) {
		if from != to {
			add(field, from, to)
		}
	}
	differs("origin", cityName(want.Origin), cityName(got.OriginCode))
	// The first check-in is on the start date.
	differs("start_date", want.StartDate, got.Stays[0].CheckIn)
	differs("travelers", strconv.Itoa(want.Travelers), strconv.Itoa(got.Travelers))
	differs("budget", strconv.Itoa(want.Budget), strconv.Itoa(got.Budget))

	have := make([]Stop, len(got.Stays))
	for i, stay := range got.Stays {
		have[i] = Stop{City: stay.City, Nights: stay.Nights}
	}
	wantCities, haveCities := cityList(want.Stops), cityList(have)
	cityText := func(stops []Stop) string { return stopText(stops, func(s Stop) string { return cityName(s.City) }) }
	nightText := func(stops []Stop) string {
		return stopText(stops, func(s Stop) string { return cityName(s.City) + " " + nightsWord(s.Nights) })
	}

	if !slices.Equal(sorted(wantCities), sorted(haveCities)) {
		add("destinations", cityText(want.Stops), cityText(have))
	}
	comparison.AddsDestinations = slices.ContainsFunc(haveCities, func(city string) bool {
		return !slices.Contains(wantCities, city)
	})
	// Order is judged on the cities both trips visit, so it is reported even
	// when the destinations changed too.
	if !slices.Equal(shared(wantCities, haveCities), shared(haveCities, wantCities)) {
		add("city_order", cityText(want.Stops), cityText(have))
	}
	differs("total_nights", strconv.Itoa(nightSum(want.Stops)), strconv.Itoa(nightSum(have)))
	// Nights are compared city by city, visit by visit, independently of order.
	if !maps.EqualFunc(nightsByCity(want.Stops), nightsByCity(have), slices.Equal[[]int]) {
		add("nights_per_city", nightText(want.Stops), nightText(have))
	}
	return comparison, nil
}

func cityList(stops []Stop) []string {
	out := make([]string, len(stops))
	for i, stop := range stops {
		out[i] = stop.City
	}
	return out
}

func sorted(list []string) []string {
	out := slices.Clone(list)
	slices.Sort(out)
	return out
}

// shared is list without the cities other never visits.
func shared(list, other []string) []string {
	out := []string{}
	for _, city := range list {
		if slices.Contains(other, city) {
			out = append(out, city)
		}
	}
	return out
}

// nightsByCity lists the nights of each visit to a city, in visit order.
func nightsByCity(stops []Stop) map[string][]int {
	out := map[string][]int{}
	for _, stop := range stops {
		out[stop.City] = append(out[stop.City], stop.Nights)
	}
	return out
}

func stopText(stops []Stop, text func(Stop) string) string {
	parts := make([]string, len(stops))
	for i, stop := range stops {
		parts[i] = text(stop)
	}
	return strings.Join(parts, ", ")
}

func nightSum(stops []Stop) int {
	total := 0
	for _, stop := range stops {
		total += stop.Nights
	}
	return total
}
