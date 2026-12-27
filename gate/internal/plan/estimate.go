package plan

import (
	"fmt"
	"math"
	"strings"
	"time"

	"portage/gate/internal/catalog"
	"portage/gate/internal/places"
)

// Estimate rules for places the sample inventory does not cover. Every
// amount is whole rupees; every result is labelled source "estimated" and is
// never a real service, timetable, fare or room.
const (
	roadFactorPercent = 130 // road km = straight-line km × 1.3
	railFactorPercent = 125 // rail km = straight-line km × 1.25

	busPaisePerKM   = 160 // ₹1.60 per road km per person
	busMinimumFare  = 200
	busMaxRoadKM    = 650
	busSpeedKMH     = 45
	busExtraMinutes = 30
	busLatestArrive = 23 * 60 // minutes after midnight

	flightBaseFare       = 2200 // per person
	flightPaisePerKM     = 420  // ₹4.20 per straight-line km per person
	flightMinimumKM      = 250
	flightBlockMinutes   = 60 // taxi, climb and descent
	flightSpeedKMH       = 700
	flightLatestArrive   = 23*60 + 59
	trainPaisePerKM      = 120 // ₹1.20 per rail km per person, shown only
	trainMinimumFare     = 150
	comfortPercent       = 175 // comfort tier = standard × 1.75
	estimateTimeRounding = 5   // minutes
)

var (
	busDepartures    = []string{"06:00", "09:00", "13:00"}
	flightDepartures = []string{"07:00", "11:00", "15:00", "18:00"}
)

// hotelTier is the estimated nightly rate per room for a city of this size.
type hotelTier struct {
	minPopulation int
	nightly       int
	kind          string
}

var hotelTiers = []hotelTier{
	{4000000, 4000, "metro"},
	{1000000, 3000, "large city"},
	{300000, 2200, "city"},
	{0, 1600, "town"},
}

const estimateRules = "Places without sample data get illustrative estimates, never quotes: Portage has not checked that any flight, bus, route, timetable or hotel exists, and departure times are placeholders. Road km = straight-line km × 1.3, rail km × 1.25. " +
	"Bus: road km × ₹1.60 per person, at least ₹200, only up to 650 road km, 45 km/h plus 30 minutes, leaving at 06:00, 09:00 or 13:00 and arriving by 23:00. " +
	"Flight: an illustrative cost for flying between the airports nearest each place, used only when both are within 80 km of an airport with scheduled flights and at least 250 km apart; an airport nearby does not mean any airline flies the route, directly or with a change. ₹2,200 plus ₹4.20 per straight-line km per person, one hour plus 700 km/h, leaving at 07:00, 11:00, 15:00 or 18:00. " +
	"Train: rail km × ₹1.20 per person, at least ₹150, shown as an IRCTC check and never added. " +
	"Hotel per room per night: ₹4,000 for 4 million people or more, ₹3,000 for 1 million, ₹2,200 for 300,000, otherwise ₹1,600; a comfort tier at 1.75× is listed and not booked. " +
	"Fares are rounded to ₹10. No road estimate to or from island territories."

// isSample reports whether a code is one of the four cities the sample
// inventory prices. Hops between two sample cities never use estimates.
func isSample(code string) bool {
	_, ok := cityNames[code]
	return ok
}

func usesEstimates(from, to string) bool {
	return !(isSample(from) && isSample(to))
}

func roundTo10(rupees int) int {
	return (rupees + 5) / 10 * 10
}

func kmOf(distance float64) int {
	return int(math.Round(distance))
}

func roadKM(straight int) int { return straight * roadFactorPercent / 100 }
func railKM(straight int) int { return straight * railFactorPercent / 100 }

func roundUpMinutes(minutes int) int {
	return (minutes + estimateTimeRounding - 1) / estimateTimeRounding * estimateTimeRounding
}

func busFare(straight int) int {
	fare := roundTo10(roadKM(straight) * busPaisePerKM / 100)
	if fare < busMinimumFare {
		return busMinimumFare
	}
	return fare
}

func busMinutes(straight int) int {
	road := roadKM(straight)
	return roundUpMinutes((road*60+busSpeedKMH-1)/busSpeedKMH + busExtraMinutes)
}

func flightFare(straight int) int {
	return roundTo10(flightBaseFare + straight*flightPaisePerKM/100)
}

func flightMinutes(straight int) int {
	return roundUpMinutes(flightBlockMinutes + (straight*60+flightSpeedKMH-1)/flightSpeedKMH)
}

func trainFare(straight int) int {
	fare := roundTo10(railKM(straight) * trainPaisePerKM / 100)
	if fare < trainMinimumFare {
		return trainMinimumFare
	}
	return fare
}

func busAllowed(a, b places.Place, straight int) bool {
	return !a.Island() && !b.Island() && roadKM(straight) <= busMaxRoadKM
}

func flightAllowed(a, b places.Place, straight int) bool {
	return a.Airport != "" && b.Airport != "" && a.Airport != b.Airport && straight >= flightMinimumKM
}

// estimatedOptions builds the estimated buses and flights for one hop. Times
// are standard slots, not timetables; an arrival after the cut-off is listed
// and not booked, like an overnight sample ride.
func estimatedOptions(from, to places.Place, date string, travelers int) ([]option, []Alternative) {
	straight := kmOf(places.DistanceKM(from, to))
	var options []option
	var skipped []Alternative
	add := func(mode, carrier, prefix, fromStation, toStation string, slots []string, minutes, perPerson, latest int) {
		for _, slot := range slots {
			depart := onDate(date, slot)
			arrive := depart.Add(time.Duration(minutes) * time.Minute)
			id := fmt.Sprintf("%s-%s", prefix, slot[:2]+slot[3:])
			midnight := onDate(date, "00:00")
			if arrive.Format("2006-01-02") != date || int(arrive.Sub(midnight).Minutes()) > latest {
				skipped = append(skipped, Alternative{
					From: from.Code, To: to.Code, Label: carrier + " at placeholder time " + slot, PerPerson: perPerson, Source: "estimated",
					Reason: "illustrative estimate only; its placeholder arrival is too late in the day, which would add a night this stay does not include",
				})
				continue
			}
			options = append(options, option{
				mode: mode, id: id, carrier: carrier, depart: depart, arrive: arrive,
				fromStation: fromStation, toStation: toStation,
				perPerson: perPerson, total: perPerson * travelers, source: "estimated",
			})
		}
	}
	if busAllowed(from, to, straight) {
		add("bus", busCarrier, "EST-BUS", "BUS-"+from.Code, "BUS-"+to.Code, busDepartures, busMinutes(straight), busFare(straight), busLatestArrive)
	}
	if flightAllowed(from, to, straight) {
		add("flight", flightCarrier, "EST-FLT", "AIR-"+from.Airport, "AIR-"+to.Airport, flightDepartures, flightMinutes(straight), flightFare(straight), flightLatestArrive)
	}
	return options, skipped
}

// Carrier names for estimated rides. They name an estimate, never an operator.
const (
	busCarrier    = "Illustrative bus estimate"
	flightCarrier = "Illustrative flight estimate"
)

// estimateWhy explains a chosen estimated ride without implying it exists.
func estimateWhy(mode, fromStation, toStation string) string {
	if mode == "flight" {
		return fmt.Sprintf("cheapest illustrative estimate that clears the transfer buffer. It prices a same-day flight between the airports nearest each place (%s and %s); Portage has not checked that any airline flies this route, directly or with a change, and the times are placeholders",
			strings.TrimPrefix(fromStation, "AIR-"), strings.TrimPrefix(toStation, "AIR-"))
	}
	return "cheapest illustrative estimate that clears the transfer buffer. It prices a same-day bus by road distance; Portage has not checked that any operator runs it, and the times are placeholders, not a timetable"
}

func estimatedTrain(from, to places.Place) Alternative {
	straight := kmOf(places.DistanceKM(from, to))
	return Alternative{
		From: from.Code, To: to.Code, Label: "IRCTC " + cityName(from.Code) + " to " + cityName(to.Code) + " (estimate)",
		PerPerson: trainFare(straight), Source: "manual",
		Reason: "check IRCTC; this distance-based estimate is not a live fare or a real train, and is not booked",
	}
}

func tierFor(population int) hotelTier {
	for _, tier := range hotelTiers {
		if population >= tier.minPopulation {
			return tier
		}
	}
	return hotelTiers[len(hotelTiers)-1]
}

// estimatedHotel stands in for a city with no sample hotel. The name says it
// is an estimate; it is never a made-up hotel.
func estimatedHotel(p places.Place) (catalog.Hotel, hotelTier) {
	tier := tierFor(p.Population)
	return catalog.Hotel{
		ID: "est-" + p.Code + "-standard", City: p.Code, Name: "Illustrative hotel estimate in " + p.Name,
		Nightly: tier.nightly, Area: "rate for a " + tier.kind + " from city size, not a real hotel",
	}, tier
}

func comfortNightly(nightly int) int {
	return roundTo10(nightly * comfortPercent / 100)
}
