package server

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"unicode/utf8"

	"portage/gate/internal/catalog"
	"portage/gate/internal/places"
	"portage/gate/internal/plan"
	"portage/gate/internal/provider"
)

// The endpoints behind the agent's tools. Each takes one JSON object, which is
// whatever a model produced, so they are stricter than the web app's routes:
// a bounded body and no unknown fields.

const (
	maxToolBody     = 16 << 10
	maxCompareBody  = 256 << 10 // two whole plans
	defaultMatches  = 5
	maxMatches      = 10
	minQueryLetters = 2
	maxQueryLetters = 80
)

type searchArgs struct {
	Query string `json:"query"`
	Limit int    `json:"limit"`
}

type cityMatch struct {
	Code    string `json:"code"`
	Name    string `json:"name"`
	Label   string `json:"label"`
	State   string `json:"state"`
	Airport string `json:"airport,omitempty"`
}

func registerTools(mux *http.ServeMux, inventory catalog.Inventory, flights provider.Flights, state *stats) {
	fail := func(w http.ResponseWriter, err error) {
		state.recordError(err.Error())
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
	}
	// price decodes a trip and prices it exactly as asked.
	price := func(w http.ResponseWriter, r *http.Request) (plan.Result, bool) {
		var request plan.Request
		if err := decodeStrict(w, r, &request, maxToolBody); err != nil {
			fail(w, err)
			return plan.Result{}, false
		}
		result, err := plan.Exact(r.Context(), inventory, flights, request)
		if err != nil {
			fail(w, err)
			return plan.Result{}, false
		}
		return result, true
	}

	mux.HandleFunc("POST /v1/tools/plan_trip", func(w http.ResponseWriter, r *http.Request) {
		if result, ok := price(w, r); ok {
			state.recordPlan(result)
			writeJSON(w, http.StatusOK, result)
		}
	})
	mux.HandleFunc("POST /v1/tools/check_budget", func(w http.ResponseWriter, r *http.Request) {
		if result, ok := price(w, r); ok {
			writeJSON(w, http.StatusOK, plan.CheckBudget(result))
		}
	})
	// The agent loop calls this itself; it is not one of the model's tools.
	mux.HandleFunc("POST /v1/tools/compare_plans", func(w http.ResponseWriter, r *http.Request) {
		var args struct {
			Requirements plan.Request `json:"requirements"`
			Plan         plan.Result  `json:"plan"`
			Original     *plan.Result `json:"original"` // the priced request, if there is one
		}
		if err := decodeStrict(w, r, &args, maxCompareBody); err != nil {
			fail(w, err)
			return
		}
		comparison, err := plan.Compare(args.Requirements, args.Plan, args.Original)
		if err != nil {
			fail(w, err)
			return
		}
		writeJSON(w, http.StatusOK, comparison)
	})
	mux.HandleFunc("POST /v1/tools/search_city", func(w http.ResponseWriter, r *http.Request) {
		args := searchArgs{Limit: defaultMatches}
		if err := decodeStrict(w, r, &args, maxToolBody); err != nil {
			fail(w, err)
			return
		}
		query := strings.TrimSpace(args.Query)
		if n := utf8.RuneCountInString(query); n < minQueryLetters || n > maxQueryLetters {
			fail(w, errors.New("query must be 2 to 80 characters"))
			return
		}
		if args.Limit < 1 || args.Limit > maxMatches {
			fail(w, errors.New("limit must be 1 to 10"))
			return
		}
		results := []cityMatch{}
		for _, match := range places.Default().Search(query, args.Limit) {
			results = append(results, cityMatch{
				Code: match.Code, Name: match.Name, Label: match.Label, State: match.State, Airport: match.Airport,
			})
		}
		writeJSON(w, http.StatusOK, map[string]any{"query": query, "results": results, "attribution": attribution})
	})
}

// decodeStrict reads exactly one JSON object with only known fields.
func decodeStrict(w http.ResponseWriter, r *http.Request, into any, limit int64) error {
	decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, limit))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(into); err != nil {
		return errors.New("invalid input: " + strings.TrimPrefix(err.Error(), "json: "))
	}
	if _, err := decoder.Token(); err != io.EOF {
		return errors.New("invalid input: expected a single JSON object")
	}
	return nil
}
