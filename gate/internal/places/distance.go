package places

import "math"

const earthRadiusKM = 6371.0

// DistanceKM is the great-circle ("as the crow flies") distance between two
// places, in kilometres. Real roads and rail lines are longer; the planner's
// estimate rules apply a detour factor on top of this.
func DistanceKM(a, b Place) float64 {
	return Haversine(a.Lat, a.Lon, b.Lat, b.Lon)
}

// Haversine is the great-circle distance between two coordinates, in kilometres.
func Haversine(lat1, lon1, lat2, lon2 float64) float64 {
	rad := math.Pi / 180
	dLat := (lat2 - lat1) * rad
	dLon := (lon2 - lon1) * rad
	h := math.Sin(dLat/2)*math.Sin(dLat/2) + math.Cos(lat1*rad)*math.Cos(lat2*rad)*math.Sin(dLon/2)*math.Sin(dLon/2)
	return 2 * earthRadiusKM * math.Asin(math.Min(1, math.Sqrt(h)))
}
