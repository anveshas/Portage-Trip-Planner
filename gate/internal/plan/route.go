package plan

import (
	"context"
	"fmt"
	"sort"
	"time"

	"portage/gate/internal/catalog"
	"portage/gate/internal/places"
	"portage/gate/internal/provider"
)

type routeMiss struct {
	From string
	To   string
	Date string
}

func (e routeMiss) Error() string {
	return fmt.Sprintf("no same-day flight or bus from %s to %s", cityName(e.From), cityName(e.To))
}

func sampleDateNote(from, to string) string {
	if usesEstimates(from, to) {
		return fmt.Sprintf("Estimates are the same on every date, so another departure date does not add a %s to %s ride. Estimates only cover a bus up to 650 road km and a flight between places with airports.", cityName(from), cityName(to))
	}
	return fmt.Sprintf("Sample fares are the same on every date, so another departure date does not add a direct %s to %s ride. A different date only helps when a live search returns one.", cityName(from), cityName(to))
}

func travel(ctx context.Context, inventory catalog.Inventory, flights provider.Flights, from, to, date string, travelers int, previous time.Time, previousStation string, first bool) ([]Leg, []Alternative, int, string, error) {
	leg, alts, failures, err := chooseLeg(ctx, inventory, flights, from, to, date, travelers, previous, previousStation, first)
	if err == nil {
		return []Leg{leg}, alts, failures, "", nil
	}
	missed, ok := err.(routeMiss)
	if !ok {
		return nil, alts, failures, "", err
	}
	hop, viaAlts, viaFailures, via, viaErr := connectVia(ctx, inventory, flights, from, to, date, travelers, previous, previousStation, first)
	alts = append(alts, viaAlts...)
	failures += viaFailures
	if viaErr != nil {
		return nil, alts, failures, "", missed
	}
	return hop, alts, failures, via, nil
}

func connectVia(ctx context.Context, inventory catalog.Inventory, flights provider.Flights, from, to, date string, travelers int, previous time.Time, previousStation string, first bool) ([]Leg, []Alternative, int, string, error) {
	codes := viaCandidates(from, to)
	var best []Leg
	var bestAlts []Alternative
	var bestVia string
	bestCost := 0
	failures := 0
	for _, via := range codes {
		firstLeg, alts1, fail1, err1 := chooseLeg(ctx, inventory, flights, from, via, date, travelers, previous, previousStation, first)
		failures += fail1
		if err1 != nil {
			continue
		}
		arrived, err := time.Parse(time.RFC3339, firstLeg.Arrive)
		if err != nil {
			continue
		}
		secondLeg, alts2, fail2, err2 := chooseLeg(ctx, inventory, flights, via, to, date, travelers, arrived, firstLeg.ToStation, false)
		failures += fail2
		if err2 != nil {
			continue
		}
		cost := firstLeg.Total + secondLeg.Total
		if bestVia == "" || cost < bestCost || (cost == bestCost && via < bestVia) {
			best = []Leg{firstLeg, secondLeg}
			bestAlts = append(append([]Alternative{}, alts1...), alts2...)
			bestVia = via
			bestCost = cost
		}
	}
	if bestVia == "" {
		return nil, nil, failures, "", fmt.Errorf("no connection")
	}
	return best, bestAlts, failures, bestVia, nil
}

// hubCount is how many large airport cities, besides the sample cities, a
// connection between estimated places may go through.
const hubCount = 6

// viaCandidates lists the cities a same-day connection may go through. Between
// two sample cities it is exactly the other sample cities, as before. Otherwise
// it adds the large airport cities nearest the route.
func viaCandidates(from, to string) []string {
	var codes []string
	for code := range cityNames {
		if code != from && code != to {
			codes = append(codes, code)
		}
	}
	if usesEstimates(from, to) {
		ix := places.Default()
		a, okA := ix.Lookup(from)
		b, okB := ix.Lookup(to)
		if okA && okB {
			type hub struct {
				code string
				km   float64
			}
			var hubs []hub
			for _, p := range ix.Places {
				if p.Airport == "" || p.Population < 1000000 || p.Code == from || p.Code == to || isSample(p.Code) {
					continue
				}
				hubs = append(hubs, hub{p.Code, places.DistanceKM(a, p) + places.DistanceKM(p, b)})
			}
			sort.Slice(hubs, func(i, j int) bool {
				if hubs[i].km != hubs[j].km {
					return hubs[i].km < hubs[j].km
				}
				return hubs[i].code < hubs[j].code
			})
			for i := 0; i < len(hubs) && i < hubCount; i++ {
				codes = append(codes, hubs[i].code)
			}
		}
	}
	sort.Strings(codes)
	return codes
}

func hopDetail(hop []Leg) string {
	if len(hop) == 0 {
		return ""
	}
	detail := hop[0].Carrier + " " + hop[0].ID
	for _, leg := range hop[1:] {
		detail += ", then " + leg.Carrier + " " + leg.ID
	}
	return detail
}

func stringsJoin(left, right string) string {
	if left == "" {
		return right
	}
	if right == "" {
		return left
	}
	return left + " " + right
}
