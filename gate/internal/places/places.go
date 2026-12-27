// Package places is the planner's list of Indian cities and towns: names,
// alternative spellings, state or union territory, coordinates, population and
// the nearest airport with scheduled flights.
//
// The data is embedded at build time (data/places.tsv.gz, made by
// tools/placesgen) and never fetched at run time. City data © GeoNames,
// licensed CC BY 4.0; airport data from OurAirports, public domain. See NOTICE.
package places

import (
	"bufio"
	"bytes"
	"compress/gzip"
	_ "embed"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"sync"
	"unicode"
)

//go:embed data/places.tsv.gz
var raw []byte

// State is one of India's 28 states or 8 union territories.
type State struct {
	Code    string `json:"code"`
	Name    string `json:"name"`
	Kind    string `json:"kind"` // "state" or "union_territory"
	aliases []string
}

// Place is a city or town with at least 1,000 people.
type Place struct {
	Code       string   `json:"code"`  // "DEL", "JAI", "BOM", "GOI" or "IN-<GeoNames id>"
	Name       string   `json:"name"`  // "Udaipur"
	Label      string   `json:"label"` // "Udaipur, Rajasthan"; unique
	StateCode  string   `json:"-"`
	State      string   `json:"state"`
	StateKind  string   `json:"state_kind"`
	Lat        float64  `json:"lat"`
	Lon        float64  `json:"lon"`
	Population int      `json:"population"`
	Airport    string   `json:"airport,omitempty"` // IATA code within 80 km, or ""
	AirportKM  int      `json:"airport_km,omitempty"`
	Aliases    []string `json:"-"`

	keyName  string
	keyLabel string
	keyAlias []string
}

// Island reports whether the place is in a union territory made of islands,
// where road estimates do not apply.
func (p Place) Island() bool {
	return p.StateCode == "01" || p.StateCode == "14"
}

// Index holds every place, looked up by code, name, alias or label.
type Index struct {
	Places []Place
	States []State
	Source string

	byCode  map[string]int
	byName  map[string][]int
	byAlias map[string][]int
	byLabel map[string]int
	byState map[string]int
}

var (
	once    sync.Once
	shared  *Index
	loadErr error
)

// Default returns the embedded index, loaded once.
func Default() *Index {
	once.Do(func() { shared, loadErr = parse(raw) })
	if loadErr != nil {
		panic(loadErr)
	}
	return shared
}

func parse(data []byte) (*Index, error) {
	zr, err := gzip.NewReader(bytes.NewReader(data))
	if err != nil {
		return nil, err
	}
	ix := &Index{
		byCode: map[string]int{}, byName: map[string][]int{}, byAlias: map[string][]int{},
		byLabel: map[string]int{}, byState: map[string]int{},
	}
	states := map[string]State{}
	scanner := bufio.NewScanner(zr)
	scanner.Buffer(make([]byte, 1<<16), 1<<20)
	for scanner.Scan() {
		f := strings.Split(scanner.Text(), "\t")
		switch f[0] {
		case "#portage-places":
			if len(f) > 2 {
				ix.Source = f[2]
			}
		case "S":
			if len(f) < 5 {
				return nil, fmt.Errorf("bad state row %q", scanner.Text())
			}
			s := State{Code: f[1], Name: f[2], Kind: f[3], aliases: split(f[4])}
			states[s.Code] = s
			ix.byState[Fold(s.Name)] = len(ix.States)
			for _, alias := range s.aliases {
				ix.byState[Fold(alias)] = len(ix.States)
			}
			ix.States = append(ix.States, s)
		case "P":
			if len(f) < 11 {
				return nil, fmt.Errorf("bad place row %q", scanner.Text())
			}
			lat, err1 := strconv.ParseFloat(f[5], 64)
			lon, err2 := strconv.ParseFloat(f[6], 64)
			pop, err3 := strconv.Atoi(f[7])
			km, err4 := strconv.Atoi(f[9])
			if err1 != nil || err2 != nil || err3 != nil || err4 != nil {
				return nil, fmt.Errorf("bad numbers in %q", scanner.Text())
			}
			state, ok := states[f[4]]
			if !ok {
				return nil, fmt.Errorf("unknown state %q for %s", f[4], f[1])
			}
			p := Place{
				Code: f[1], Name: f[2], Label: f[3], StateCode: state.Code, State: state.Name, StateKind: state.Kind,
				Lat: lat, Lon: lon, Population: pop, Airport: f[8], AirportKM: km, Aliases: split(f[10]),
			}
			p.keyName, p.keyLabel = Fold(p.Name), Fold(p.Label)
			for _, alias := range p.Aliases {
				p.keyAlias = append(p.keyAlias, Fold(alias))
			}
			i := len(ix.Places)
			if _, dup := ix.byCode[p.Code]; dup {
				return nil, fmt.Errorf("duplicate code %s", p.Code)
			}
			if _, dup := ix.byLabel[p.keyLabel]; dup {
				return nil, fmt.Errorf("duplicate label %s", p.Label)
			}
			ix.byCode[p.Code] = i
			ix.byLabel[p.keyLabel] = i
			ix.byName[p.keyName] = append(ix.byName[p.keyName], i)
			for _, key := range p.keyAlias {
				ix.byAlias[key] = append(ix.byAlias[key], i)
			}
			ix.Places = append(ix.Places, p)
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}
	if len(ix.Places) == 0 || len(ix.States) != 36 {
		return nil, fmt.Errorf("place data incomplete: %d places, %d states", len(ix.Places), len(ix.States))
	}
	return ix, nil
}

func split(field string) []string {
	if field == "" {
		return nil
	}
	return strings.Split(field, "|")
}

// Lookup finds a place by its code, ignoring case ("del", "in-1253986").
func (ix *Index) Lookup(code string) (Place, bool) {
	i, ok := ix.byCode[strings.ToUpper(strings.TrimSpace(code))]
	if !ok {
		return Place{}, false
	}
	return ix.Places[i], true
}

// dominance is how many times larger the biggest same-named place must be
// for a bare name ("Udaipur") to mean it without asking.
const dominance = 5

// ResolveError explains why text did not name exactly one place.
type ResolveError struct {
	Text    string
	Matches []Place
	State   *State
}

func (e *ResolveError) Error() string {
	switch {
	case e.State != nil:
		return fmt.Sprintf("%s is a %s, not a city. Pick a city or town in it", e.State.Name, strings.ReplaceAll(e.State.Kind, "_", " "))
	case len(e.Matches) > 1:
		labels := make([]string, 0, len(e.Matches))
		for _, p := range e.Matches {
			labels = append(labels, p.Label)
		}
		return fmt.Sprintf("several places are called %s: %s. Add the state, for example %q", strings.TrimSpace(e.Text), strings.Join(labels, "; "), e.Matches[0].Label)
	default:
		return "unknown city " + strings.TrimSpace(e.Text)
	}
}

// Resolve turns a code, a label ("Udaipur, Rajasthan"), a name or a common
// alternative spelling into one place. A bare name shared by several places
// resolves only when a sample city has it or one place is far larger.
func (ix *Index) Resolve(text string) (Place, error) {
	text = strings.TrimSpace(text)
	if p, ok := ix.Lookup(text); ok {
		return p, nil
	}
	key := Fold(text)
	if key == "" {
		return Place{}, &ResolveError{Text: text}
	}
	if i, ok := ix.byLabel[key]; ok {
		return ix.Places[i], nil
	}
	if name, region, ok := strings.Cut(text, ","); ok {
		if si, found := ix.byState[Fold(region)]; found {
			state := ix.States[si]
			var inState []int
			for _, i := range append(append([]int{}, ix.byName[Fold(name)]...), ix.byAlias[Fold(name)]...) {
				if ix.Places[i].StateCode == state.Code && !contains(inState, i) {
					inState = append(inState, i)
				}
			}
			if p, ok := ix.pick(inState); ok {
				return p, nil
			}
			if len(inState) > 1 {
				return Place{}, &ResolveError{Text: text, Matches: ix.sorted(inState, 5)}
			}
		}
		return Place{}, &ResolveError{Text: text}
	}
	for _, keys := range [][]int{ix.byName[key], ix.byAlias[key]} {
		if p, ok := ix.pick(keys); ok {
			return p, nil
		}
		if len(keys) > 1 {
			return Place{}, &ResolveError{Text: text, Matches: ix.sorted(keys, 5)}
		}
	}
	if si, ok := ix.byState[key]; ok {
		state := ix.States[si]
		return Place{}, &ResolveError{Text: text, State: &state}
	}
	return Place{}, &ResolveError{Text: text}
}

func contains(list []int, v int) bool {
	for _, x := range list {
		if x == v {
			return true
		}
	}
	return false
}

func (ix *Index) pick(candidates []int) (Place, bool) {
	if len(candidates) == 0 {
		return Place{}, false
	}
	if len(candidates) == 1 {
		return ix.Places[candidates[0]], true
	}
	for _, i := range candidates {
		if !strings.HasPrefix(ix.Places[i].Code, "IN-") {
			return ix.Places[i], true // a sample city wins its own name
		}
	}
	list := ix.sorted(candidates, len(candidates))
	if list[0].Population >= dominance*list[1].Population {
		return list[0], true
	}
	return Place{}, false
}

func (ix *Index) sorted(candidates []int, limit int) []Place {
	list := make([]Place, 0, len(candidates))
	for _, i := range candidates {
		list = append(list, ix.Places[i])
	}
	sort.SliceStable(list, func(a, b int) bool {
		if list[a].Population != list[b].Population {
			return list[a].Population > list[b].Population
		}
		return list[a].Label < list[b].Label
	})
	if len(list) > limit {
		list = list[:limit]
	}
	return list
}

// Match is one search result. Matched says which spelling matched, when it
// was an alternative name ("Bombay").
type Match struct {
	Place
	Matched string `json:"matched,omitempty"`
}

// Search returns up to limit places for what someone has typed so far:
// exact names first, then name and alias prefixes, then word prefixes, then a
// state's largest places when the text names a state, each group by population.
func (ix *Index) Search(query string, limit int) []Match {
	q := Fold(query)
	if len([]rune(q)) < 2 || limit <= 0 {
		return []Match{}
	}
	type scored struct {
		i       int
		score   int
		matched string
	}
	var hits []scored
	stateCode := ""
	if len(q) >= 3 {
		if si, ok := ix.byState[q]; ok {
			stateCode = ix.States[si].Code
		}
	}
	for i := range ix.Places {
		p := &ix.Places[i]
		score, matched := 100, ""
		switch {
		case p.keyName == q || p.keyLabel == q:
			score = 0
		case strings.HasPrefix(p.keyName, q) || strings.HasPrefix(p.keyLabel, q):
			score = 1
		}
		if score > 2 {
			for j, alias := range p.keyAlias {
				if alias == q {
					score, matched = 2, p.Aliases[j]
					break
				}
				if score > 3 && strings.HasPrefix(alias, q) {
					score, matched = 3, p.Aliases[j]
				}
			}
		}
		if score > 4 && wordPrefix(p.keyName, q) {
			score = 4
		}
		if score > 5 && stateCode != "" && p.StateCode == stateCode {
			score = 5
		}
		if score < 100 {
			hits = append(hits, scored{i, score, matched})
		}
	}
	sort.Slice(hits, func(a, b int) bool {
		pa, pb := ix.Places[hits[a].i], ix.Places[hits[b].i]
		if hits[a].score != hits[b].score {
			return hits[a].score < hits[b].score
		}
		if pa.Population != pb.Population {
			return pa.Population > pb.Population
		}
		return pa.Label < pb.Label
	})
	if len(hits) > limit {
		hits = hits[:limit]
	}
	out := make([]Match, 0, len(hits))
	for _, h := range hits {
		out = append(out, Match{Place: ix.Places[h.i], Matched: h.matched})
	}
	return out
}

func wordPrefix(key, q string) bool {
	for _, word := range strings.Fields(key) {
		if strings.HasPrefix(word, q) {
			return true
		}
	}
	return false
}

// Fold lowercases text, strips common diacritics and punctuation, and
// collapses spaces, so "Thāne", "thane" and "THANE " compare equal.
func Fold(s string) string {
	var b strings.Builder
	space := false
	for _, r := range strings.ToLower(s) {
		r = plain(r)
		if unicode.IsLetter(r) || unicode.IsDigit(r) {
			if space && b.Len() > 0 {
				b.WriteByte(' ')
			}
			b.WriteRune(r)
			space = false
			continue
		}
		if r == '\'' || r == '.' {
			continue // "Ban'galore", "St. Thomas"
		}
		space = true
	}
	return b.String()
}

func plain(r rune) rune {
	switch {
	case r < 128:
		return r
	case strings.ContainsRune("āáàâäãåą", r):
		return 'a'
	case strings.ContainsRune("īíìîïı", r):
		return 'i'
	case strings.ContainsRune("ūúùûü", r):
		return 'u'
	case strings.ContainsRune("ēéèêëę", r):
		return 'e'
	case strings.ContainsRune("ōóòôöõø", r):
		return 'o'
	case r == 'ṭ':
		return 't'
	case r == 'ḍ':
		return 'd'
	case strings.ContainsRune("ṇñńṅ", r):
		return 'n'
	case strings.ContainsRune("ṛŕ", r):
		return 'r'
	case strings.ContainsRune("śṣšş", r):
		return 's'
	case r == 'ḥ':
		return 'h'
	case strings.ContainsRune("ṃṁ", r):
		return 'm'
	case r == 'ḷ':
		return 'l'
	case strings.ContainsRune("çč", r):
		return 'c'
	case r == '’' || r == 'ʼ' || r == '‘':
		return '\''
	}
	return r
}
