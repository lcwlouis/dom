#include "csqlite_harden.h"

static int set(sqlite3 *db, int option, int value) {
    int now = -1;
    if (sqlite3_db_config(db, option, value, &now) != SQLITE_OK) return SQLITE_ERROR;
    return now == value ? SQLITE_OK : SQLITE_ERROR;
}

/* Defensive mode refuses anything that could change the schema or corrupt the file; the schema may call no
   function with side effects; no trigger, view or extension ever runs; no other database can be attached. The reader only reads its own tables. */
int dom_harden(sqlite3 *db) {
    if (set(db, SQLITE_DBCONFIG_DEFENSIVE, 1)) return SQLITE_ERROR;
    if (set(db, SQLITE_DBCONFIG_TRUSTED_SCHEMA, 0)) return SQLITE_ERROR;
    if (set(db, SQLITE_DBCONFIG_ENABLE_TRIGGER, 0)) return SQLITE_ERROR;
    if (set(db, SQLITE_DBCONFIG_ENABLE_VIEW, 0)) return SQLITE_ERROR;
    sqlite3_limit(db, SQLITE_LIMIT_ATTACHED, 0); /* no second database, so nothing can be created on disk */
    if (sqlite3_limit(db, SQLITE_LIMIT_ATTACHED, -1) != 0) return SQLITE_ERROR;
    /* Off by default. macOS's SQLite leaves extension loading out altogether and refuses the option. */
    int now = -1;
    if (sqlite3_db_config(db, SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, 0, &now) == SQLITE_OK && now != 0) return SQLITE_ERROR;
    return SQLITE_OK;
}
