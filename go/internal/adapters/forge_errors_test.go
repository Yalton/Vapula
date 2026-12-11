package adapters

import (
	"context"
	"fmt"
	"net"
	"testing"
)

func TestIsTransient(t *testing.T) {
	cases := []struct {
		err  error
		want bool
	}{
		{nil, false},
		{&StatusError{Code: 502}, true},
		{&StatusError{Code: 503}, true},
		{&StatusError{Code: 429}, true},
		{fmt.Errorf("get repo: %w", &StatusError{Code: 404}), false},
		{&StatusError{Code: 401}, false},
		{context.DeadlineExceeded, true},
		{context.Canceled, false},
		{&net.OpError{Op: "dial", Err: fmt.Errorf("connection refused")}, true},
		{fmt.Errorf("decode: unexpected token"), false},
	}
	for _, c := range cases {
		if got := IsTransient(c.err); got != c.want {
			t.Errorf("IsTransient(%v) = %v, want %v", c.err, got, c.want)
		}
	}
}
