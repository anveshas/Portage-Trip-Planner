// Command placesgen builds gate/internal/places/data/places.tsv.gz, the
// embedded list of Indian cities and towns the planner can price.
//
// It runs offline, by hand, on files downloaded beforehand; the gate never
// fetches anything at run time. Sources:
//
//	GeoNames (CC BY 4.0, https://creativecommons.org/licenses/by/4.0/)
//	  https://download.geonames.org/export/dump/cities1000.zip  (unzip it)
//	  https://download.geonames.org/export/dump/admin1CodesASCII.txt
//	  https://download.geonames.org/export/dump/admin2Codes.txt
//	OurAirports (public domain)
//	  https://davidmegginson.github.io/ourairports-data/airports.csv
//
// Usage:
//
//	go run ./tools/placesgen -in /path/to/downloads -downloaded 2026-12-27 \
//	    -out internal/places/data/places.tsv.gz
package main

import (
	"bufio"
	"compress/gzip"
	"encoding/csv"
	"flag"
	"fmt"
	"io"
	"log"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"unicode"
)

// The four sample cities keep their short codes and display names, so the
// sample inventory, the tests and the ₹50,540 self-check are unchanged.
var sampleCodes = map[string]struct{ code, name string }{
	"1273294": {"DEL", "Delhi"},
	"1269515": {"JAI", "Jaipur"},
	"1275339": {"BOM", "Mumbai"},
	"1260607": {"GOI", "Goa"}, // Panaji, where the sample Goa hotel is
}

// Display names where GeoNames' ASCII name is not the usual English spelling.
var nameOverrides = map[string]string{
	"1260607": "Panaji",
	"1273467": "Darjeeling",
	"1268008": "Kanyakumari",
}

// Extra spellings people commonly type that GeoNames lacks for these places.
var extraAliases = map[string][]string{
	"1260607": {"Panaji", "Panjim"},
	"1273294": {"Dilli", "NCT Delhi"},
	"1277333": {"Bangalore"},
	"1264527": {"Madras"},
	"1275004": {"Calcutta"},
	"1278994": {"Allahabad"},
	"1270642": {"Gurgaon"},
	"1278149": {"Chhatrapati Sambhajinagar"},
	"1253102": {"Vizag"},
	"1259425": {"Pondicherry"},
	"1254163": {"Trivandrum"},
	"1273874": {"Cochin"},
	"1253405": {"Banaras", "Benares", "Kashi"},
	"1259385": {"Sri Vijaya Puram"},
}

// States and Union Territories. GeoNames gives the names; the kind and the
// official long name for Andaman and Nicobar are fixed here.
var unionTerritories = map[string]bool{
	"01": true, "05": true, "07": true, "12": true, "14": true, "22": true, "41": true, "52": true,
}
var stateNameOverrides = map[string]string{"01": "Andaman and Nicobar Islands"}
var stateAliases = map[string][]string{
	"01": {"Andaman and Nicobar", "Andaman & Nicobar", "Andaman", "Andamans"},
	"12": {"Jammu & Kashmir", "J&K", "Kashmir"},
	"21": {"Orissa"},
	"22": {"Pondicherry"},
	"39": {"Uttaranchal"},
	"52": {"Dadra and Nagar Haveli", "Daman and Diu", "DNH and DD"},
	"07": {"NCT of Delhi", "National Capital Territory of Delhi"},
	"40": {"Telengana"},
}

const (
	airportReachKM = 80
	maxAliases     = 16
)

type place struct {
	id, code, name, label, admin1, admin2 string
	lat, lon                              float64
	population                            int
	aliases                               []string
	airport                               string
	airportKM                             int
}

func main() {
	in := flag.String("in", "", "directory with the downloaded source files")
	out := flag.String("out", "internal/places/data/places.tsv.gz", "output file")
	downloaded := flag.String("downloaded", "", "date the sources were downloaded, YYYY-MM-DD")
	flag.Parse()
	if *in == "" || *downloaded == "" {
		log.Fatal("-in and -downloaded are required")
	}

	states := readStates(filepath.Join(*in, "admin1CodesASCII.txt"))
	districts := readDistricts(filepath.Join(*in, "admin2Codes.txt"))
	airports := readAirports(filepath.Join(*in, "airports.csv"))
	places := readPlaces(filepath.Join(*in, "cities1000.txt"))

	for i := range places {
		p := &places[i]
		// Within reach, prefer the bigger airport, then the nearer one.
		best, bestRank, bestKM := "", 3, math.MaxFloat64
		for _, a := range airports {
			km := haversine(p.lat, p.lon, a.lat, a.lon)
			if km > airportReachKM {
				continue
			}
			if a.rank < bestRank || (a.rank == bestRank && km < bestKM) {
				best, bestRank, bestKM = a.iata, a.rank, km
			}
		}
		if best != "" {
			p.airport, p.airportKM = best, int(math.Round(bestKM))
		}
	}
	labelPlaces(places, states, districts)

	if err := write(*out, *downloaded, states, places); err != nil {
		log.Fatal(err)
	}
	log.Printf("wrote %s: %d places, %d states and union territories, %d airports", *out, len(places), len(states), len(airports))
}

type state struct{ code, name, kind string }

func readStates(path string) map[string]state {
	states := map[string]state{}
	for _, f := range lines(path) {
		if len(f) < 2 || !strings.HasPrefix(f[0], "IN.") {
			continue
		}
		code := strings.TrimPrefix(f[0], "IN.")
		name := f[1]
		if override, ok := stateNameOverrides[code]; ok {
			name = override
		}
		kind := "state"
		if unionTerritories[code] {
			kind = "union_territory"
		}
		states[code] = state{code, name, kind}
	}
	if len(states) != 36 {
		log.Fatalf("expected 28 states and 8 union territories, got %d", len(states))
	}
	return states
}

func readDistricts(path string) map[string]string {
	districts := map[string]string{}
	for _, f := range lines(path) {
		if len(f) >= 3 && strings.HasPrefix(f[0], "IN.") {
			districts[f[0]] = f[2]
		}
	}
	return districts
}

type airport struct {
	iata     string
	rank     int // 0 large, 1 medium, 2 small
	lat, lon float64
}

func readAirports(path string) []airport {
	file, err := os.Open(path)
	if err != nil {
		log.Fatal(err)
	}
	defer file.Close()
	reader := csv.NewReader(file)
	header, err := reader.Read()
	if err != nil {
		log.Fatal(err)
	}
	col := map[string]int{}
	for i, name := range header {
		col[name] = i
	}
	var airports []airport
	for {
		row, err := reader.Read()
		if err == io.EOF {
			break
		}
		if err != nil {
			log.Fatal(err)
		}
		kind := row[col["type"]]
		if row[col["iso_country"]] != "IN" || row[col["scheduled_service"]] != "yes" || row[col["iata_code"]] == "" ||
			(kind != "large_airport" && kind != "medium_airport" && kind != "small_airport") {
			continue
		}
		lat, _ := strconv.ParseFloat(row[col["latitude_deg"]], 64)
		lon, _ := strconv.ParseFloat(row[col["longitude_deg"]], 64)
		rank := map[string]int{"large_airport": 0, "medium_airport": 1, "small_airport": 2}[kind]
		airports = append(airports, airport{row[col["iata_code"]], rank, lat, lon})
	}
	sort.Slice(airports, func(i, j int) bool { return airports[i].iata < airports[j].iata })
	return airports
}

func readPlaces(path string) []place {
	skip := map[string]bool{"PPLX": true, "PPLH": true, "PPLQ": true, "PPLW": true}
	var places []place
	for _, f := range lines(path) {
		if len(f) < 15 || f[8] != "IN" || skip[f[7]] {
			continue
		}
		lat, _ := strconv.ParseFloat(f[4], 64)
		lon, _ := strconv.ParseFloat(f[5], 64)
		pop, _ := strconv.Atoi(f[14])
		p := place{id: f[0], code: "IN-" + f[0], name: f[2], admin1: f[10], admin2: f[11], lat: lat, lon: lon, population: pop}
		if override, ok := nameOverrides[p.id]; ok {
			p.name = override
		}
		if sample, ok := sampleCodes[p.id]; ok {
			p.code, p.name = sample.code, sample.name
		}
		p.aliases = aliasesFor(p, f[1], f[3])
		places = append(places, p)
	}
	for id := range sampleCodes {
		found := false
		for _, p := range places {
			found = found || p.id == id
		}
		if !found {
			log.Fatalf("sample city %s is missing from the source", id)
		}
	}
	sort.Slice(places, func(i, j int) bool {
		if places[i].population != places[j].population {
			return places[i].population > places[j].population
		}
		return places[i].id < places[j].id
	})
	return places
}

// aliasesFor keeps Latin-script spellings only, deduplicated, at most maxAliases.
func aliasesFor(p place, utfName, alternates string) []string {
	seen := map[string]bool{fold(p.name): true}
	var out []string
	add := func(alias string) {
		alias = strings.TrimSpace(alias)
		key := fold(alias)
		if len(key) < 3 || len(alias) > 40 || seen[key] || !latin(alias) {
			return
		}
		seen[key] = true
		out = append(out, alias)
	}
	for _, alias := range extraAliases[p.id] {
		add(alias)
	}
	add(asciiFold(utfName))
	for _, alias := range strings.Split(alternates, ",") {
		if len(out) >= maxAliases {
			break
		}
		add(asciiFold(alias))
	}
	return out
}

// labelPlaces gives every place a unique "Name, State" label, adding the
// district (then a number) only where a name repeats within a state.
func labelPlaces(places []place, states map[string]state, districts map[string]string) {
	groups := map[string][]int{}
	for i, p := range places {
		key := fold(p.name) + "|" + p.admin1
		groups[key] = append(groups[key], i)
	}
	for _, idx := range groups {
		for rank, i := range idx { // idx is in population order
			p := &places[i]
			stateName := states[p.admin1].name
			switch {
			case p.code == "GOI":
				p.label = "Goa (Panaji), " + stateName
			case rank == 0:
				p.label = p.name + ", " + stateName
			default:
				district := districts["IN."+p.admin1+"."+p.admin2]
				if district == "" || fold(district) == fold(p.name) {
					district = p.name + " " + strconv.Itoa(rank+1)
				}
				p.label = p.name + " (" + district + "), " + stateName
			}
		}
	}
	seen := map[string]int{}
	for i := range places {
		key := fold(places[i].label)
		seen[key]++
		if seen[key] > 1 {
			places[i].label = strings.Replace(places[i].label, ",", " "+strconv.Itoa(seen[key])+",", 1)
		}
	}
}

func write(path, downloaded string, states map[string]state, places []place) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	file, err := os.Create(path)
	if err != nil {
		return err
	}
	defer file.Close()
	zw, err := gzip.NewWriterLevel(file, gzip.BestCompression)
	if err != nil {
		return err
	}
	w := bufio.NewWriter(zw)
	fmt.Fprintf(w, "#portage-places\tv1\tGeoNames cities1000 (CC BY 4.0) and OurAirports (public domain), downloaded %s\n", downloaded)
	var codes []string
	for code := range states {
		codes = append(codes, code)
	}
	sort.Strings(codes)
	for _, code := range codes {
		s := states[code]
		fmt.Fprintf(w, "S\t%s\t%s\t%s\t%s\n", s.code, s.name, s.kind, strings.Join(stateAliases[code], "|"))
	}
	for _, p := range places {
		fmt.Fprintf(w, "P\t%s\t%s\t%s\t%s\t%.4f\t%.4f\t%d\t%s\t%d\t%s\n",
			p.code, p.name, p.label, p.admin1, p.lat, p.lon, p.population, p.airport, p.airportKM, strings.Join(p.aliases, "|"))
	}
	if err := w.Flush(); err != nil {
		return err
	}
	return zw.Close()
}

func lines(path string) [][]string {
	file, err := os.Open(path)
	if err != nil {
		log.Fatal(err)
	}
	defer file.Close()
	var out [][]string
	scanner := bufio.NewScanner(file)
	scanner.Buffer(make([]byte, 1<<20), 1<<24)
	for scanner.Scan() {
		out = append(out, strings.Split(scanner.Text(), "\t"))
	}
	if err := scanner.Err(); err != nil {
		log.Fatal(err)
	}
	return out
}

func latin(s string) bool {
	for _, r := range s {
		if r > unicode.MaxLatin1 && !unicode.In(r, unicode.Latin) {
			return false
		}
		if unicode.IsDigit(r) {
			return false
		}
	}
	return true
}

// asciiFold strips the diacritics GeoNames uses in Indian names (ā, ī, ū, ṭ, ...).
func asciiFold(s string) string {
	var b strings.Builder
	for _, r := range s {
		switch {
		case r < 128:
			b.WriteRune(r)
		case strings.ContainsRune("āáàâäãåą", r):
			b.WriteRune('a')
		case strings.ContainsRune("ĀÁÀÂÄÃÅ", r):
			b.WriteRune('A')
		case strings.ContainsRune("īíìîïı", r):
			b.WriteRune('i')
		case strings.ContainsRune("ĪÍÌÎÏ", r):
			b.WriteRune('I')
		case strings.ContainsRune("ūúùûü", r):
			b.WriteRune('u')
		case strings.ContainsRune("ŪÚÙÛÜ", r):
			b.WriteRune('U')
		case strings.ContainsRune("ēéèêëę", r):
			b.WriteRune('e')
		case strings.ContainsRune("ĒÉÈÊË", r):
			b.WriteRune('E')
		case strings.ContainsRune("ōóòôöõø", r):
			b.WriteRune('o')
		case strings.ContainsRune("ŌÓÒÔÖÕØ", r):
			b.WriteRune('O')
		case strings.ContainsRune("ṭ", r):
			b.WriteRune('t')
		case strings.ContainsRune("ḍ", r):
			b.WriteRune('d')
		case strings.ContainsRune("ṇñńṅ", r):
			b.WriteRune('n')
		case strings.ContainsRune("ṛŕ", r):
			b.WriteRune('r')
		case strings.ContainsRune("śṣšş", r):
			b.WriteRune('s')
		case strings.ContainsRune("ŚṢŠŞ", r):
			b.WriteRune('S')
		case strings.ContainsRune("ḥ", r):
			b.WriteRune('h')
		case strings.ContainsRune("ṃṁ", r):
			b.WriteRune('m')
		case strings.ContainsRune("ḷ", r):
			b.WriteRune('l')
		case strings.ContainsRune("çč", r):
			b.WriteRune('c')
		case strings.ContainsRune("ḳ", r):
			b.WriteRune('k')
		case r == '’' || r == 'ʼ' || r == '‘':
			b.WriteRune('\'')
		default:
			b.WriteRune(r)
		}
	}
	return b.String()
}

func fold(s string) string {
	return strings.ToLower(strings.Join(strings.FieldsFunc(asciiFold(s), func(r rune) bool {
		return !unicode.IsLetter(r) && !unicode.IsDigit(r)
	}), " "))
}

func haversine(lat1, lon1, lat2, lon2 float64) float64 {
	const earthKM = 6371.0
	rad := math.Pi / 180
	dLat := (lat2 - lat1) * rad
	dLon := (lon2 - lon1) * rad
	a := math.Sin(dLat/2)*math.Sin(dLat/2) + math.Cos(lat1*rad)*math.Cos(lat2*rad)*math.Sin(dLon/2)*math.Sin(dLon/2)
	return 2 * earthKM * math.Asin(math.Sqrt(a))
}
