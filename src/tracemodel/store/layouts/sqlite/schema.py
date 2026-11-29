"""The tables of the SQLite layout (see `__init__` for what each holds)."""

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS lmodel(mv INTEGER PRIMARY KEY, dims TEXT, items TEXT, item_dims TEXT, sizes TEXT)",
    "CREATE TABLE IF NOT EXISTS label(mv INT, dim INT, id INT, label TEXT, rank INT, PRIMARY KEY (mv, dim, id)) WITHOUT ROWID",
    "CREATE UNIQUE INDEX IF NOT EXISTS label_by_name ON label(mv, dim, label)",
    "CREATE INDEX IF NOT EXISTS label_by_rank ON label(mv, dim, rank)",
    "CREATE TABLE IF NOT EXISTS cell(mv INT, item INT, coord_id INT, value TEXT, commit_id INT, PRIMARY KEY (mv, item, coord_id)) WITHOUT ROWID",
    ("CREATE TABLE IF NOT EXISTS version(mv INT, item INT, coord_id INT, commit_id INT, value TEXT, source TEXT, "
     "PRIMARY KEY (mv, item, coord_id, commit_id)) WITHOUT ROWID"),
    ("CREATE TABLE IF NOT EXISTS calc(mv INT, item INT, coord_id INT, state TEXT, value TEXT, err TEXT, commit_id INT, "
     "PRIMARY KEY (mv, item, coord_id)) WITHOUT ROWID"),
    ("CREATE TABLE IF NOT EXISTS edge(mv INT, src_item INT, src_coord INT, dst_item INT, dst_coord INT, "
     "PRIMARY KEY (mv, src_item, src_coord, dst_item, dst_coord)) WITHOUT ROWID"),
    "CREATE INDEX IF NOT EXISTS edge_dst ON edge(mv, dst_item, dst_coord)",
    ("CREATE TABLE IF NOT EXISTS check_edge(mv INT, src_item INT, src_coord INT, check_id TEXT, run_key TEXT, "
     "PRIMARY KEY (mv, src_item, src_coord, check_id, run_key)) WITHOUT ROWID"),
    ("CREATE TABLE IF NOT EXISTS check_run(mv INT, check_id TEXT, run_key TEXT, passed INT, why TEXT, cells TEXT, commit_id INT, "
     "PRIMARY KEY (mv, check_id, run_key)) WITHOUT ROWID"),
)
TABLES = frozenset({"lmodel", "label", "cell", "version", "calc", "edge", "check_edge", "check_run"})
