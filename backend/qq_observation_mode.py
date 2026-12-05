"""Apply deployment observation mode through the existing endpoint owner."""
from .domain import Principal, future


def apply_before_ingress(control):
    if not control.qq_observation_only:
        return
    with control.store.connect() as connection:
        rows = connection.execute(
            "SELECT endpoint_id,owner_scope FROM endpoints "
            "WHERE kind='qq' AND status='PUBLISHED'").fetchall()
    for row in rows:
        principal = Principal("config-observation", "system:config", "operator",
                              row["owner_scope"], ("system.operator",), "", future(60))
        view = control.get_endpoint(principal, row["endpoint_id"])
        if view["data"]["configuration"].get("outbound_enabled") is not True:
            continue
        # A failure stops application startup. No transport has started yet;
        # an interrupted DRAFT is deliberately not silently republished.
        view = control.mutate_endpoint(principal, row["endpoint_id"], {
            "expected_version": view["version"],
            "patch": {"configuration": {"outbound_enabled": False}}}, "update")
        for action in ("validate", "publish"):
            view = control.mutate_endpoint(principal, row["endpoint_id"],
                {"expected_version": view["version"]}, action)
