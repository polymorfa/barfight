package main

import (
	"database/sql"
	"time"

	_ "github.com/jackc/pgx/v5/stdlib"
)

// The driver and the pool that HyperMeow's own benchmark uses.
func init() {
	setups["postgres-pgx"] = func() container {
		return open("pgx", postgres, func(db *sql.DB) { pool(8, 4)(db); db.SetConnMaxIdleTime(time.Minute) })
	}
}
