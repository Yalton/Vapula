package adapters

import (
	"context"
	"fmt"
	"net"
	"testing"
)

func TestReadAnswerOfAFailedRequest(t *testing.T) {
	clean, conflict := func() bool { return true }, func() bool { return false }
	busy := &StatusError{Code: 405, Busy: true}
	for _, c := range []struct {
		err   error
		clean func() bool // set for a merge
		want  CIState
	}{
		{&StatusError{Code: 502}, nil, CIAway},
		{&StatusError{Code: 503}, clean, CIAway},
		{&StatusError{Code: 522}, nil, CIAway},
		{&StatusError{Code: 500}, nil, CIPending},
		{&StatusError{Code: 429}, nil, CIPending},
		{&StatusError{Code: 500, Refused: true}, nil, CIFailure},
		{fmt.Errorf("get repo: %w", &StatusError{Code: 404}), nil, CIFailure},
		{&StatusError{Code: 401}, conflict, CIFailure},
		{&StatusError{Code: 409}, nil, CIFailure},
		{&StatusError{Code: 409}, clean, CIConflict},
		{busy, clean, CIPending},
		{busy, conflict, CIConflict},
		{context.DeadlineExceeded, nil, CIAway},
		{context.Canceled, nil, CIFailure},
		{&net.OpError{Op: "dial", Err: fmt.Errorf("connection refused")}, nil, CIAway},
		{fmt.Errorf("decode: unexpected token"), nil, CIFailure},
	} {
		if got := ReadAnswer(nil, c.err, c.clean); got != c.want {
			t.Errorf("ReadAnswer(%v) = %q, want %q", c.err, got, c.want)
		}
	}
}
