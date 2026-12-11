package bench

import (
	"embed"
	"io/fs"
)

//go:embed suites
var embedded embed.FS

// Suites holds the suites shipped with Vapula, one directory each.
var Suites fs.FS = mustSub(embedded, "suites")

func mustSub(f fs.FS, dir string) fs.FS {
	sub, err := fs.Sub(f, dir)
	if err != nil {
		panic(err)
	}
	return sub
}
