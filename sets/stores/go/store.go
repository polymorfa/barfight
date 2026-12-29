package main

import (
	"context"
	"slices"

	"LIBRARY/store"
	"LIBRARY/store/sqlstore"
	"github.com/lib/pq"
	_ "github.com/mattn/go-sqlite3"
)

type container interface{ NewDevice() *store.Device }

// openStore opens the SQL store of the library as its own documentation shows it. Without a choice, the in-memory store of this repository.
func openStore() container {
	open := func(dialect, address string) container {
		c, err := sqlstore.New(context.Background(), dialect, address, logger{"store"})
		if err != nil {
			err = &loadError{err}
		}
		check(err)
		return c
	}
	switch {
	case slices.Contains(cfg.Opts, "store:sqlite"):
		return open("sqlite3", "file:/work/store/whatsmeow.db?_foreign_keys=on")
	case slices.Contains(cfg.Opts, "store:postgres"):
		sqlstore.PostgresArrayWrapper = pq.Array
		return open("postgres", "postgres://postgres@127.0.0.1:5432/postgres?sslmode=disable")
	}
	return newMemContainer(logger{})
}

type loadError struct{ error }

func (e *loadError) Error() string { return "load: store: " + e.error.Error() }
