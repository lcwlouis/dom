#include <sqlite3.h>

/* sqlite3_db_config is variadic, so Swift cannot call it. Returns SQLITE_OK only when every setting took. */
int dom_harden(sqlite3 *db);
