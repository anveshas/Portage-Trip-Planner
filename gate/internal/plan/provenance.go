package plan

import (
	"strings"
	"time"
)

const (
	liveQuoteTTL   = 15 * time.Minute
	sampleQuoteTTL = 24 * time.Hour
)

func quoteMeta(source string, retrieved time.Time) (currency, status, expires string) {
	currency = "INR"
	switch source {
	case "live":
		return currency, "live_test", retrieved.Add(liveQuoteTTL).Format(time.RFC3339)
	case "sample":
		return currency, "sample", retrieved.Add(sampleQuoteTTL).Format(time.RFC3339)
	case "estimated":
		return currency, "estimated", ""
	case "calculated":
		return currency, "calculated", ""
	case "manual":
		return currency, "manual", ""
	default:
		return currency, source, ""
	}
}

func describe(kind, source string) (providerName, quote string) {
	switch source {
	case "live":
		return "Amadeus test", "Amadeus test search result, not a guaranteed fare and not commercial availability"
	case "estimated":
		switch kind {
		case "hotel":
			return "Portage estimate model", "illustrative rate from city size; not a real hotel, price or reservation, and cannot be booked"
		case "bus":
			return "Portage estimate model", "illustrative cost from road distance; placeholder times, not a timetable; no bus operator or route was checked, and it cannot be booked"
		case "flight":
			return "Portage estimate model", "illustrative cost from distance between the nearest airports; no airline, route, timetable or fare was checked, and it cannot be booked"
		}
		return "Portage cost rules", "estimate, not a receipt"
	case "calculated":
		return "Portage cost rules", "calculated from the booked lines"
	default:
		if kind == "hotel" {
			return "Portage sample inventory", "sample rate, not a confirmed reservation"
		}
		return "Portage sample inventory", "sample fare, not a confirmed ticket"
	}
}

func transportLine(leg Leg) Line {
	label := leg.Carrier + " " + leg.ID + " " + leg.FromName + " to " + leg.ToName
	if leg.Source == "estimated" {
		// An estimate has no service number; its ID is only a key.
		label = leg.Carrier + ", " + leg.FromName + " to " + leg.ToName
	}
	return Line{
		Kind: leg.Mode, Label: label,
		Amount: leg.Total, Source: leg.Source, Counted: true,
	}
}

func finish(result *Result, retrieved time.Time) {
	stamp := retrieved.Format(time.RFC3339)
	result.RetrievedAt = stamp
	result.Booked = true
	if result.RequestedTotal == 0 {
		result.RequestedTotal = result.Total
	}
	if result.MinimumBudget == 0 {
		result.MinimumBudget = result.Total
	}
	if result.Reductions == nil {
		result.Reductions = []Reduction{}
	}
	sampleRide := false
	liveRide := false
	estimatedPrice := false
	for i := range result.Legs {
		providerName, quote := describe(result.Legs[i].Mode, result.Legs[i].Source)
		result.Legs[i].Provider = providerName
		result.Legs[i].Quote = quote
		result.Legs[i].RetrievedAt = stamp
		result.Legs[i].Currency, result.Legs[i].DataStatus, result.Legs[i].ExpiresAt = quoteMeta(result.Legs[i].Source, retrieved)
		if result.Legs[i].Source == "sample" {
			sampleRide = true
		}
		if result.Legs[i].Source == "live" {
			liveRide = true
		}
		if result.Legs[i].Source == "estimated" {
			estimatedPrice = true
		}
	}
	for i := range result.Stays {
		result.Stays[i].Provider, result.Stays[i].Quote = describe("hotel", result.Stays[i].Source)
		result.Stays[i].RetrievedAt = stamp
		result.Stays[i].Currency, result.Stays[i].DataStatus, result.Stays[i].ExpiresAt = quoteMeta(result.Stays[i].Source, retrieved)
		if result.Stays[i].Source == "estimated" {
			estimatedPrice = true
		}
	}
	for i := range result.Lines {
		result.Lines[i].Provider, result.Lines[i].Quote = describe(result.Lines[i].Kind, result.Lines[i].Source)
		result.Lines[i].RetrievedAt = stamp
		result.Lines[i].Currency, result.Lines[i].DataStatus, result.Lines[i].ExpiresAt = quoteMeta(result.Lines[i].Source, retrieved)
	}
	if result.Recovery != nil {
		for i := range result.Recovery.Suggestions {
			if result.Recovery.Suggestions[i].Total == 0 {
				result.Recovery.Suggestions[i].Total = result.Total
				result.Recovery.Suggestions[i].Fits = result.FitsBudget
			}
		}
	}
	var notes []string
	if sampleRide {
		notes = append(notes, "Rides marked sample are from the Portage development inventory, retrieved at "+stamp+". They are not confirmed tickets.")
	}
	if estimatedPrice {
		notes = append(notes, "Rides and hotels marked estimated are illustrative costs that Portage works out from distance and city size. Portage has not checked that any such flight, bus, route or hotel exists, and their departure times are placeholders, not timetables. They are not available services and cannot be booked.")
	}
	if liveRide {
		notes = append(notes, "Rides marked live are Amadeus test search results, retrieved at "+stamp+". A test search is not commercial availability and the fare can change before booking.")
	}
	result.FareNotice = strings.Join(notes, " ")
}
