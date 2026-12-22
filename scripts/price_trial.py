"""Deterministic replay of B-arm margins from uncancelled sales, not worker ticks."""

DAY = 86400

# One indexed lookup per candidate, bounded by the fixed experiment cohort.
# Keep all order timestamps in epoch seconds (including during a worker restart).
TRIAL_FIELD = """
, CASE WHEN NOT COALESCE(sp.no_price_change,false) AND s.profit_mode='amount'
        AND COALESCE(sp.current_status,'') NOT IN ('warehouse','deleted','rms_deleted','delete_pending')
  THEN (SELECT jsonb_build_object(
       'rule', t.rules->(pr.id::text), 'initial',m.initial, 'start',extract(epoch FROM t.started_at),
       'now',extract(epoch FROM statement_timestamp()), 'events',m.offline,
       'sales',(SELECT jsonb_agg(jsonb_build_array(extract(epoch FROM o.order_datetime),l.units)
                               ORDER BY o.order_datetime,o.id)
                FROM rakuten_sale_lines l JOIN rakuten_orders o ON o.id=l.order_row_id
                WHERE l.store_id=sp.store_id AND l.asin=sp.asin AND o.store_id=l.store_id
                  AND o.order_datetime>=t.started_at AND o.order_datetime<LEAST(t.ends_at,statement_timestamp())))
    FROM price_trials t JOIN price_trial_members m ON m.trial_id=t.id
    WHERE t.store_id=s.id AND t.closed_at IS NULL AND t.started_at<=statement_timestamp()
      AND t.ends_at>statement_timestamp() AND m.product_id=sp.id AND m.asin=sp.asin AND m.arm='B')
  END AS trial
"""


def active_seconds(start, end, events):
    since, active, total = start, True, 0
    for at, available in events:
        if at > end:
            break
        if active:
            total += max(0, at - since)
        active, since = available, max(start, at)
    return total + (max(0, end - since) if active else 0)


def margin(state):
    rule = state["rule"]
    value = rule["initial"] if state["initial"] else rule["normal"]
    last = state["start"]
    recent = []

    def decay(end):
        days = int(active_seconds(last, end, state["events"]) // DAY)
        reduction = (rule["drop"] if days >= rule["wait"] else 0)
        if days >= rule["long_wait"]:
            reduction += rule["long_drop"]
        return max(rule["floor"], value - reduction)

    for at, units in state["sales"] or ():
        value = decay(at)
        # Each complete group of N in the rolling window gets the larger
        # increment INSTEAD of one ordinary step, including multi-unit orders.
        recent = [t for t in recent if at - t <= rule["window"] * DAY]
        bursts, remain = divmod(len(recent) + units, rule["count"])
        gain = units * rule["up"] + bursts * (rule["burst"] - rule["up"])
        value = min(rule["ceiling"], value + gain)
        recent = [at] * remain if bursts else recent + [at] * units
        last = at
    return decay(state["now"])
