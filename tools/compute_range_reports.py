"""Read-only SQL reports for the standard compute acceptance fixture.

Use one client, consecutive, disjoint anchor slices and the existing deadline.
First measure forward prefix matches, then look back at earlier payload suffixes.
The latter report grows with the number of historical records available to
each anchor. It never replays a slice from the first report.
"""


def report_slice(rows, first, left, width):
    if (any(type(n) is not int for n in (rows, first, left, width)) or
            not 1 <= first <= left <= rows or width < 1):
        raise ValueError("invalid report interval")
    forward = first == 1
    right = min(left + width - 1, rows - int(forward))
    if right < left:
        raise ValueError("no other records for this anchor")
    if forward:
        join = "a.id < b.id"
        metric = "sum(length(a.payload)-length(replace(a.payload,left(b.payload,2),'')))"
        pairs = (right - left + 1) * (2 * rows - left - right) // 2
    else:
        join = "a.id > b.id"
        metric = ("sum(length(a.payload)-length(replace(a.payload,right(b.payload,2),'')))"
                  " + sum(length(b.payload)-length(replace(b.payload,right(a.payload,2),'')))")
        pairs = (right - left + 1) * (left + right - 2) // 2
    query = (f"SELECT count(*) AS pairs, {metric} AS shared "
             f"FROM public.helm_acceptance a JOIN public.helm_acceptance b ON {join} "
             f"WHERE a.id BETWEEN {left} AND {right}")
    return right, query, pairs


def verify_slice(history, left, right, pairs, total, shared, limit):
    if (any(type(n) is not int for n in (left, right, pairs, total, shared, limit)) or
            left != (history[-1][1] + 1 if history else 1) or right < left or
            pairs <= 0 or total != pairs or limit < 1 or not 0 <= shared <= total * limit):
        raise ValueError("non-contiguous report or unexpected query result")


def ceiling_window(samples, ceiling, max_gap_ms):
    """Return longest continuous, confirmed ceiling interval in report time."""
    if (type(ceiling) is not int or type(max_gap_ms) is not int or ceiling < 1 or
            max_gap_ms < 1):
        raise ValueError("invalid observation limits")
    previous = start = None
    longest = 0
    for sample in samples:
        if sample["stage"] != "continuation":
            start = None
            continue
        current = sample["ms"]
        if (type(current) is not int or current < 0 or
                previous is not None and current <= previous):
            raise ValueError("invalid time order")
        if previous is not None and current - previous > max_gap_ms:
            start = None
        previous = current
        cpus = (sample["api"], sample["vm"], sample["target"])
        if any(type(v) is int and v > ceiling for v in cpus):
            raise ValueError("observed CPU above selected maximum")
        if (sample["apiPhase"] != "Running" or sample["vmPhase"] != "Running" or
                not all(type(v) is int and v == ceiling for v in cpus)):
            start = None
            continue
        if start is None:
            start = current
        longest = max(longest, current - start)
    return longest
