package store

import (
	"context"
	"errors"
	"fmt"
	"path/filepath"
	"testing"
	"time"
)

// A session sends at most MailSendsPerHour messages an hour and a recipient
// holds at most MailQueueLimit unread ones; a retry of a sent clientRef is
// not counted (vap-ygek.9).
func TestMailLimitsPerSenderAndRecipient(t *testing.T) {
	st, err := Open(filepath.Join(t.TempDir(), "vapula.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	ctx := context.Background()
	now := time.Now()
	n := 0
	send := func(sender, to, ref string, at time.Time) error {
		n++
		_, _, err := st.SendCoordMailOnce(ctx, CoordMail{ID: fmt.Sprintf("m%d", n), SenderSession: sender,
			SenderPrincipal: sender, RecipientKey: to, Body: "hi", CreatedAt: at.Unix(), ExpiresAt: at.Add(24 * time.Hour).Unix()},
			"s:"+to, ref)
		return err
	}
	for i := 0; i < MailSendsPerHour; i++ {
		if err := send("cs-a", "cs-b", fmt.Sprintf("r%d", i), now); err != nil {
			t.Fatalf("send %d: %v", i, err)
		}
	}
	if err := send("cs-a", "cs-b", "", now); !errors.Is(err, ErrMailRateLimited) {
		t.Fatalf("send %d in an hour: %v, want ErrMailRateLimited", MailSendsPerHour+1, err)
	}
	if err := send("cs-a", "cs-b", "r0", now); err != nil {
		t.Fatalf("retry of a sent clientRef: %v", err)
	}
	if err := send("cs-c", "cs-b", "", now); err != nil {
		t.Fatalf("another sender: %v", err)
	}
	if err := send("cs-a", "cs-b", "", now.Add(61*time.Minute)); err != nil {
		t.Fatalf("an hour later: %v", err)
	}

	// Fill cs-full's mailbox from many senders.
	first := fmt.Sprintf("m%d", n+1)
	for i := 0; i < MailQueueLimit; i++ {
		if err := send(fmt.Sprintf("cs-s%d", i), "cs-full", "", now); err != nil {
			t.Fatalf("fill %d: %v", i, err)
		}
	}
	if err := send("cs-x", "cs-full", "", now); !errors.Is(err, ErrMailboxFull) {
		t.Fatalf("send to a full mailbox: %v, want ErrMailboxFull", err)
	}
	// Reading one message makes room again.
	if ok, err := st.AckCoordMailFor(ctx, first, "cs-full"); err != nil || !ok {
		t.Fatalf("ack %s: %v %v", first, ok, err)
	}
	if err := send("cs-x", "cs-full", "", now); err != nil {
		t.Fatalf("send after one was read: %v", err)
	}
}
