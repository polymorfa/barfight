package main

import (
	"context"
	"database/sql"
	"fmt"
	"strings"
	"sync/atomic"

	"LIBRARY/store"
	"LIBRARY/store/sqlstore"
	"github.com/lib/pq"
	_ "github.com/mattn/go-sqlite3"
	_ "go.mau.fi/util/dbutil/litestream" // the driver sqlite3-fk-wal, which is go-sqlite3 with a few settings
)

type container interface{ NewDevice() *store.Device }

const postgres = "postgres://postgres@127.0.0.1:5432/postgres?sslmode=disable"

// The ways to open the SQL store of the library that are compared. set.json says for each where it comes from.
var setups = map[string]func() container{
	// The line in the documentation of both libraries. It leaves database/sql at its defaults: any number of connections, of which two stay open.
	"sqlite": func() container { return open("sqlite3", "file:/work/store/whatsmeow.db?_foreign_keys=on", nil) },
	// The same line, but a file for each account.
	"sqlite-files": func() container { return new(perAccount) },
	// The driver, the address and the pool that the configuration of mautrix-whatsapp names, the bridge by the author of whatsmeow.
	"sqlite-bridge": func() container {
		return open("sqlite3-fk-wal", "file:/work/store/whatsmeow.db?_txlock=immediate", pool(5, 1))
	},
	"postgres":        func() container { return open("postgres", postgres, nil) },
	"postgres-bridge": func() container { return open("postgres", postgres, pool(5, 1)) },
	// As many connections as Baileys and zapo have unless told otherwise, and all of them stay open.
	"postgres-pool": func() container { return open("postgres", postgres, pool(10, 10)) },
}

// openStore opens the SQL store that the configuration names. Without one, the in-memory store of this repository.
func openStore() container {
	for _, o := range cfg.Opts {
		if name, ok := strings.CutPrefix(o, "store:"); ok {
			if setups[name] == nil {
				check(&loadError{fmt.Errorf("unknown setup")})
			}
			return setups[name]()
		}
	}
	return newMemContainer(logger{})
}

func pool(open, idle int) func(*sql.DB) {
	return func(db *sql.DB) { db.SetMaxOpenConns(open); db.SetMaxIdleConns(idle) }
}

func open(driver, address string, set func(*sql.DB)) container {
	dialect := "sqlite3"
	if !strings.HasPrefix(driver, "sqlite3") {
		dialect = "postgres"
	}
	if driver == "postgres" {
		sqlstore.PostgresArrayWrapper = pq.Array
	}
	db, err := sql.Open(driver, address)
	failed(err)
	if set != nil {
		set(db)
	}
	c := sqlstore.NewWithDB(db, dialect, logger{"store"})
	failed(c.Upgrade(context.Background()))
	return c
}

func failed(err error) {
	if err != nil {
		check(&loadError{err})
	}
}

type perAccount struct{ n atomic.Int64 }

func (f *perAccount) NewDevice() *store.Device {
	return open("sqlite3", fmt.Sprintf("file:/work/store/whatsmeow-%d.db?_foreign_keys=on", f.n.Add(1)), nil).NewDevice()
}

type loadError struct{ error }

func (e *loadError) Error() string { return "load: store: " + e.error.Error() }
