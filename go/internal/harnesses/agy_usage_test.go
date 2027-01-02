package harnesses

import "testing"

// The reply of a real `agy -p /usage`, cut down: the week is the Gemini
// group's, and a reply without it is an error, never 0.
func TestParseAgyWeek(t *testing.T) {
	out := `warning: invalid permission rules
{"command":{"name":"usage","data":{"groups":[{"name":"Claude and GPT models","buckets":[{"window":"weekly","remaining_fraction":0.9}]},` +
		`{"name":"Gemini Models","buckets":[{"window":"5h","remaining_fraction":0.1},{"window":"weekly","remaining_fraction":0,"reset_time":"2027-01-04T16:51:16Z"}]}]}}}`
	used, reset, err := ParseAgyWeek([]byte(out))
	if err != nil || used != 100 || reset.Day() != 4 {
		t.Fatalf("ParseAgyWeek = %v %v %v; want 100 until January 4", used, reset, err)
	}
	if _, _, err := ParseAgyWeek([]byte(`{"command":{"data":{"groups":[{"name":"Gemini Models","buckets":[{"window":"weekly"}]}]}}}`)); err == nil {
		t.Fatal("a reply without a remaining share was read")
	}
}
