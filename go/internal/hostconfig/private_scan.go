package hostconfig

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strings"
)

// PrivateScan is config.json "private_scan": the private data a job's branch
// must not carry to a repository the public can read: every one the forge does
// not call private, every one PublicList says is public, and every watcher
// repair. Patterns and Allow replace the defaults.
type PrivateScan struct {
	Patterns map[string]string `json:"patterns,omitempty"` // kind -> regexp
	Allow    string            `json:"allow,omitempty"`    // matches that may be published
	Base     string            `json:"base,omitempty"`     // set per job
	// PublicList is "owner/name:path" of a file on the forge listing the
	// repositories that are mirrored elsewhere and who can read the mirror.
	PublicList string `json:"public_list,omitempty"`
	ScanAll    bool   `json:"-"` // set when private_scan has a mistake
}

// ParsePrivateScan reads config.json "private_scan". On a mistake it returns
// the built-in patterns (the zero value) and what is wrong.
func ParsePrivateScan(raw []byte) (PrivateScan, error) {
	var p PrivateScan
	if len(raw) == 0 {
		return p, nil
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&p); err != nil {
		return PrivateScan{}, err
	}
	exprs := maps.Clone(p.Patterns)
	if exprs == nil {
		exprs = map[string]string{}
	}
	if p.Allow != "" {
		exprs["allow"] = p.Allow
	}
	for _, name := range slices.Sorted(maps.Keys(exprs)) {
		re, err := regexp.Compile(exprs[name])
		if err != nil {
			return PrivateScan{}, fmt.Errorf("%s: %w", name, err)
		}
		if re.MatchString("") {
			return PrivateScan{}, fmt.Errorf("%s: the pattern matches empty text", name)
		}
	}
	if _, _, _, ok := p.PublicListFile(); p.PublicList != "" && !ok {
		return PrivateScan{}, errors.New(`public_list: want "owner/name:path"`)
	}
	return p, nil
}

// PublicListFile is PublicList's repository and path, and whether it names them.
func (p PrivateScan) PublicListFile() (owner, repo, path string, ok bool) {
	name, path, _ := strings.Cut(p.PublicList, ":")
	owner, repo, _ = strings.Cut(name, "/")
	return owner, repo, path, owner != "" && repo != "" && path != ""
}
