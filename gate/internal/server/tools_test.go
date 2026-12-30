package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

const demoTrip = `{"origin":"DEL","start_date":"2026-12-10","travelers":2,"budget":80000,"stops":[{"city":"JAI","nights":2},{"city":"BOM","nights":2}]}`

func post(t *testing.T, handler http.Handler, path, body string) (int, map[string]any) {
	t.Helper()
	recorder := httptest.NewRecorder()
	handler.ServeHTTP(recorder, httptest.NewRequest(http.MethodPost, path, strings.NewReader(body)))
	var decoded map[string]any
	if err := json.Unmarshal(recorder.Body.Bytes(), &decoded); err != nil {
		t.Fatalf("%s: %v", path, err)
	}
	return recorder.Code, decoded
}

func TestPlanTripToolPricesExactlyWhatWasAsked(t *testing.T) {
	handler := New()
	code, body := post(t, handler, "/v1/tools/plan_trip", demoTrip)
	if code != http.StatusOK || body["total"] != float64(50540) || body["fits_budget"] != true {
		t.Fatalf("%d %v", code, body["total"])
	}
	// /v1/plan would swap in a cheaper shape here. The tool must not.
	code, body = post(t, handler, "/v1/tools/plan_trip", strings.Replace(demoTrip, "80000", "40000", 1))
	if code != http.StatusOK || body["total"] != float64(50540) || body["fits_budget"] != false || body["adjusted"] != false {
		t.Fatalf("%d total=%v fits=%v adjusted=%v", code, body["total"], body["fits_budget"], body["adjusted"])
	}
	if stays := body["stays"].([]any); len(stays) != 2 {
		t.Fatalf("stays %d", len(stays))
	}
}

func TestCheckBudgetTool(t *testing.T) {
	handler := New()
	code, body := post(t, handler, "/v1/tools/check_budget", strings.Replace(demoTrip, "80000", "40000", 1))
	if code != http.StatusOK || body["booked"] != true || body["fits_budget"] != false ||
		body["total"] != float64(50540) || body["over_by"] != float64(10540) || body["remaining"] != float64(0) {
		t.Fatalf("%d %v", code, body)
	}
	if notice, _ := body["fare_notice"].(string); !strings.Contains(notice, "not confirmed tickets") {
		t.Fatalf("fare notice %q", notice)
	}
	sum := 0.0
	for _, amount := range body["costs"].(map[string]any) {
		sum += amount.(float64)
	}
	if sum != 50540 {
		t.Fatalf("costs add to %v", sum)
	}
	_, body = post(t, handler, "/v1/tools/check_budget", demoTrip)
	if body["fits_budget"] != true || body["remaining"] != float64(29460) || body["over_by"] != float64(0) {
		t.Fatalf("%v", body)
	}
}

func TestSearchCityTool(t *testing.T) {
	handler := New()
	code, body := post(t, handler, "/v1/tools/search_city", `{"query":"udai","limit":3}`)
	results, _ := body["results"].([]any)
	if code != http.StatusOK || len(results) == 0 || len(results) > 3 {
		t.Fatalf("%d %v", code, body)
	}
	first := results[0].(map[string]any)
	if first["code"] != "IN-1253986" || first["label"] != "Udaipur, Rajasthan" {
		t.Fatalf("%v", first)
	}
	if _, found := first["population"]; found {
		t.Error("the tool result should stay small")
	}
	code, body = post(t, handler, "/v1/tools/search_city", `{"query":"zzzzqq"}`)
	if results, ok := body["results"].([]any); code != http.StatusOK || !ok || len(results) != 0 {
		t.Fatalf("no match should be an empty list: %d %v", code, body)
	}
}

func TestToolsRejectBadInput(t *testing.T) {
	handler := New()
	cases := map[string][]string{
		"/v1/tools/plan_trip": {
			`{`, `[]`, demoTrip + demoTrip,
			strings.Replace(demoTrip, `"budget"`, `"max_budget"`, 1),
			strings.Replace(demoTrip, `"travelers":2`, `"travelers":"2"`, 1),
			strings.Replace(demoTrip, `"travelers":2`, `"travelers":9`, 1),
			`{"origin":"` + strings.Repeat("a", maxToolBody) + `"}`,
		},
		"/v1/tools/check_budget": {`{}`, strings.Replace(demoTrip, `"JAI"`, `"XYZ"`, 1)},
		"/v1/tools/search_city": {
			`{}`, `{"query":"a"}`, `{"query":"goa","limit":0}`, `{"query":"goa","limit":11}`, `{"query":"goa","extra":1}`,
		},
	}
	for path, bodies := range cases {
		for _, input := range bodies {
			code, body := post(t, handler, path, input)
			if code != http.StatusBadRequest || body["error"] == "" {
				t.Errorf("%s %.80s: %d %v", path, input, code, body)
			}
		}
	}
}

func TestComparePlansAcceptsTheGatesOwnPlans(t *testing.T) {
	handler := New()
	fetch := func(body string) string {
		recorder := httptest.NewRecorder()
		handler.ServeHTTP(recorder, httptest.NewRequest(http.MethodPost, "/v1/tools/plan_trip", strings.NewReader(body)))
		return recorder.Body.String()
	}
	original := fetch(demoTrip)
	want := `{"requirements":` + strings.Replace(demoTrip, `"JAI"`, `"Jaipur"`, 1)
	shorter := fetch(strings.Replace(demoTrip, `{"city":"BOM","nights":2}`, `{"city":"BOM","nights":1}`, 1))
	code, body := post(t, handler, "/v1/tools/compare_plans", want+`,"plan":`+shorter+`,"original":`+original+`}`)
	if code != http.StatusOK || len(body["changes"].([]any)) != 2 || body["saves"].(float64) <= 0 {
		t.Fatalf("%d %v", code, body)
	}
	// The requested trip changes nothing, and needs no baseline.
	code, body = post(t, handler, "/v1/tools/compare_plans", want+`,"plan":`+original+`,"original":null}`)
	if code != http.StatusOK || len(body["changes"].([]any)) != 0 || body["fits_budget"] != true {
		t.Fatalf("%d %v", code, body)
	}
	for name, input := range map[string]string{
		"no plan": want + `}`,
		"too big": want + `,"plan":` + original + strings.Repeat(" ", maxCompareBody) + `}`,
	} {
		if code, _ := post(t, handler, "/v1/tools/compare_plans", input); code != http.StatusBadRequest {
			t.Errorf("%s: %d", name, code)
		}
	}
}
