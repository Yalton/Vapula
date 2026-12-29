package harnesses

import (
	"slices"
	"testing"
)

// vap-j235: every agy the fleet starts has AI-credit overage switched off for
// the session, whatever the settings.json in its writable home says.
func TestEveryAgyRunHasCreditsSwitchedOff(t *testing.T) {
	argv := BuildRuntimeCommand("antigravity", "Gemini 3 Flash", "do the task")
	i := slices.Index(argv, "--settings")
	if i < 0 || i+1 >= len(argv) || argv[i+1] != `{"useG1Credits":false}` {
		t.Fatalf("agy argv = %q; want --settings {\"useG1Credits\":false}", argv)
	}
	if p := slices.Index(argv, "-p"); p < 0 || argv[p+1] != "do the task" {
		t.Fatalf("agy argv = %q; the prompt must stay the -p value", argv)
	}
}

// The balance is read from agy 1.4.12's real /credits reply, from an older
// key, and after other output; a reply without a balance is an error.
func TestParseAgyCredits(t *testing.T) {
	real := `{"type":"result","status":"SUCCESS","response":"Upgrade\thttps://antigravity.google/g1-upgrade\n","duration_seconds":0,"num_turns":0,` +
		`"usage":{"input_tokens":0,"output_tokens":0},"command":{"name":"credits","data":{"remaining_credits":0,"upgrade_uri":"https://antigravity.google/g1-upgrade"}}}`
	for name, tc := range map[string]struct {
		out  string
		want float64
	}{
		"agy 1.4.12, none left": {real, 0},
		"older key":             {`{"command":{"data":{"remainingCredits":250}}}`, 250},
		"after a log line":      {"Loading...\n" + `{"command":{"data":{"remaining_credits":12.5}}}`, 12.5},
	} {
		got, err := ParseAgyCredits([]byte(tc.out))
		if err != nil || got != tc.want {
			t.Errorf("%s: ParseAgyCredits = %v, %v; want %v", name, got, err, tc.want)
		}
	}
	for name, out := range map[string]string{
		"no balance":        `{"command":{"data":{"upgrade_uri":"x"}}}`,
		"negative":          `{"command":{"data":{"remaining_credits":-1}}}`,
		"not a number":      `{"command":{"data":{"remaining_credits":"0"}}}`,
		"an error from agy": `Error: --settings: unknown setting "useG1Credits"`,
		"nothing":           ``,
	} {
		if got, err := ParseAgyCredits([]byte(out)); err == nil {
			t.Errorf("%s: ParseAgyCredits = %v, nil; want an error", name, got)
		}
	}
}
