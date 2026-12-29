package plan

// BudgetCheck is the money side of a priced trip, without the itinerary.
type BudgetCheck struct {
	Booked     bool      `json:"booked"`
	FitsBudget bool      `json:"fits_budget"`
	Budget     int       `json:"budget"`
	Total      int       `json:"total"`
	Remaining  int       `json:"remaining"`
	OverBy     int       `json:"over_by"`
	Costs      CostSplit `json:"costs"`
	// FareNotice says how far the prices can be trusted.
	FareNotice string `json:"fare_notice"`
	// Reason says why nothing was booked. It is empty for a booked trip.
	Reason string `json:"reason,omitempty"`
}

// CostSplit groups the counted lines. The six amounts add up to the total.
type CostSplit struct {
	Transport   int `json:"transport"`
	Hotel       int `json:"hotel"`
	HotelTax    int `json:"hotel_tax"`
	Meals       int `json:"meals"`
	Local       int `json:"local"`
	Contingency int `json:"contingency"`
}

// CheckBudget summarises a result from Exact or Build. An unbooked trip has no
// total, so it neither fits the budget nor has money remaining.
func CheckBudget(result Result) BudgetCheck {
	check := BudgetCheck{Booked: result.Booked, Budget: result.Budget, FareNotice: result.FareNotice}
	if !result.Booked {
		check.Reason = result.Adjustment
		return check
	}
	check.FitsBudget = result.FitsBudget
	check.Total = result.Total
	check.Remaining = max(result.Budget-result.Total, 0)
	check.OverBy = max(result.Total-result.Budget, 0)
	for _, line := range result.Lines {
		if !line.Counted {
			continue
		}
		switch line.Kind {
		case "hotel":
			check.Costs.Hotel += line.Amount
		case "tax":
			check.Costs.HotelTax += line.Amount
		case "meals":
			check.Costs.Meals += line.Amount
		case "local":
			check.Costs.Local += line.Amount
		case "contingency":
			check.Costs.Contingency += line.Amount
		default: // a transport line's kind is its mode: flight, bus and so on
			check.Costs.Transport += line.Amount
		}
	}
	return check
}
