"""KPI values are kept as history, and a KPI can only be changed from its own team."""
from brain.core import db_pg


def _clean(pg_conn, ws):
    cur = pg_conn.cursor()
    db_pg._set_ws(pg_conn, ws)
    for table in ("kpi_history", "team_kpis"):
        cur.execute(f"DELETE FROM {table} WHERE workspace_id=%s", (ws,))
    pg_conn.commit()
    cur.close()


def _kpis(pg_conn, ws, team):
    return db_pg.get_team_goals(pg_conn, ws, team)["kpis"]


def test_values_are_recorded_and_repeats_are_not(pg_conn, ws_id):
    try:
        kid = db_pg.upsert_team_kpi(pg_conn, ws_id, "sales",
                                    {"name": "Revenue", "target": "500", "current": "100"})
        assert db_pg.update_team_kpi_current(pg_conn, ws_id, "sales", kid, "180")
        assert db_pg.update_team_kpi_current(pg_conn, ws_id, "sales", kid, "180")   # unchanged
        assert db_pg.update_team_kpi_current(pg_conn, ws_id, "sales", kid, "250")
        k = _kpis(pg_conn, ws_id, "sales")[0]
        assert [h["value"] for h in k["history"]] == ["100", "180", "250"]
        assert k["current"] == "250"
    finally:
        _clean(pg_conn, ws_id)


def test_a_kpi_cannot_be_changed_from_another_team(pg_conn, ws_id):
    try:
        kid = db_pg.upsert_team_kpi(pg_conn, ws_id, "sales", {"name": "Revenue", "current": "1"})
        assert db_pg.update_team_kpi_current(pg_conn, ws_id, "legal", kid, "999") is False
        # Re-sending the id under another team must not overwrite the original.
        db_pg.upsert_team_kpi(pg_conn, ws_id, "legal", {"id": kid, "name": "Hijacked", "current": "999"})
        k = _kpis(pg_conn, ws_id, "sales")[0]
        assert (k["name"], k["current"]) == ("Revenue", "1")
    finally:
        _clean(pg_conn, ws_id)


def test_deleting_a_kpi_deletes_its_history(pg_conn, ws_id):
    try:
        kid = db_pg.upsert_team_kpi(pg_conn, ws_id, "sales", {"name": "Revenue", "current": "1"})
        assert db_pg.delete_team_kpi(pg_conn, ws_id, "sales", kid)
        cur = pg_conn.cursor()
        cur.execute("SELECT count(*) AS n FROM kpi_history WHERE workspace_id=%s", (ws_id,))
        assert cur.fetchone()["n"] == 0
        cur.close()
    finally:
        _clean(pg_conn, ws_id)
