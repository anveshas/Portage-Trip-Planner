package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func get(t *testing.T, handler http.Handler, path string) (int, map[string]any) {
	t.Helper()
	recorder := httptest.NewRecorder()
	handler.ServeHTTP(recorder, httptest.NewRequest(http.MethodGet, path, nil))
	var body map[string]any
	if err := json.Unmarshal(recorder.Body.Bytes(), &body); err != nil {
		t.Fatalf("%s: %v", path, err)
	}
	return recorder.Code, body
}

func TestCitySearchEndpoint(t *testing.T) {
	handler := New()
	code, body := get(t, handler, "/v1/cities?q=udai&limit=3")
	results, _ := body["results"].([]any)
	if code != http.StatusOK || len(results) == 0 || len(results) > 3 {
		t.Fatalf("search: %d %v", code, body)
	}
	first := results[0].(map[string]any)
	if first["label"] != "Udaipur, Rajasthan" || first["code"] != "IN-1253986" || first["state_kind"] != "state" {
		t.Errorf("first result %v", first)
	}
	if !strings.Contains(body["attribution"].(string), "GeoNames") {
		t.Error("search must carry attribution")
	}
	if code, body := get(t, handler, "/v1/cities?q=b"); code != http.StatusOK || len(body["results"].([]any)) != 0 {
		t.Errorf("one letter should return nothing: %d %v", code, body)
	}
	for _, bad := range []string{"/v1/cities?q=goa&limit=0", "/v1/cities?q=goa&limit=99", "/v1/cities?q=goa&limit=x", "/v1/cities?q=" + strings.Repeat("a", 81)} {
		if code, _ := get(t, handler, bad); code != http.StatusBadRequest {
			t.Errorf("%s: %d", bad, code)
		}
	}
}

func TestCityResolveEndpoint(t *testing.T) {
	handler := New()
	code, body := get(t, handler, "/v1/cities/resolve?name=Bombay")
	if place, _ := body["place"].(map[string]any); code != http.StatusOK || place["code"] != "BOM" {
		t.Fatalf("resolve: %d %v", code, body)
	}
	code, body = get(t, handler, "/v1/cities/resolve?name=Manali")
	if code != http.StatusNotFound || len(body["matches"].([]any)) < 2 {
		t.Fatalf("ambiguous: %d %v", code, body)
	}
	code, body = get(t, handler, "/v1/cities/resolve?name=Atlantis")
	if code != http.StatusNotFound || body["error"] != "unknown city Atlantis" {
		t.Fatalf("unknown: %d %v", code, body)
	}
}

func TestPlanAcceptsCityNames(t *testing.T) {
	handler := New()
	recorder := httptest.NewRecorder()
	request := httptest.NewRequest(http.MethodPost, "/v1/plan", strings.NewReader(
		`{"origin":"Delhi","start_date":"2026-12-10","travelers":2,"budget":80000,"stops":[{"city":"Udaipur, Rajasthan","nights":2},{"city":"Bombay","nights":2}]}`))
	handler.ServeHTTP(recorder, request)
	var body map[string]any
	_ = json.Unmarshal(recorder.Body.Bytes(), &body)
	if recorder.Code != http.StatusOK || body["valid"] != true || body["route"] != "Delhi → Udaipur, Rajasthan → Mumbai → Delhi" {
		t.Fatalf("%d %v", recorder.Code, body)
	}
}
