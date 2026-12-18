"""Independent result evaluation; never expose this module or golds as agent tools.

official_score follows the pinned Spider2 column-vector comparison rules using
stdlib CSV inference (not the upstream pandas executable). strict_score adds
one-to-one column mapping and whole-row correspondence, preserving duplicate
rows and NULL-versus-zero. Neither metric proves SQL equivalence on unseen data.
"""
import csv
import hashlib
import json
import math
from pathlib import Path

NULL_TEXT = {"", "#N/A", "#N/A N/A", "#NA", "-1.#IND", "-1.#QNAN", "-NaN", "-nan", "1.#IND", "1.#QNAN", "<NA>", "N/A", "NA", "NULL", "NaN", "None", "n/a", "nan", "null"}
TOLERANCE = 1e-2


def _infer_column(values):
    nonnull = [v for v in values if v not in NULL_TEXT]
    numeric = bool(nonnull)
    numbers = {}
    for value in nonnull:
        try:
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("nonfinite")
            numbers[value] = number
        except ValueError:
            numeric = False
            break
    if numeric:
        integral = len(nonnull) == len(values) and all(v.lstrip("+-").isdigit() for v in nonnull)
        return [None if v in NULL_TEXT else int(v) if integral else numbers[v] for v in values]
    if nonnull and all(v in {"True", "False"} for v in nonnull):
        return [None if v in NULL_TEXT else v == "True" for v in values]
    return [None if v in NULL_TEXT else v for v in values]


def read_table(path):
    path = Path(path)
    if path.suffix == ".json":
        obj = json.loads(path.read_text(encoding="utf-8"))
        columns, rows = obj["columns"], obj["rows"]
    else:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            records = list(csv.reader(handle))
        if not records:
            raise ValueError("Empty file has no column header")
        columns, raw = records[0], records[1:]
        if any(len(row) != len(columns) for row in raw):
            raise ValueError("Ragged CSV rows")
        vectors = [_infer_column([row[i] for row in raw]) for i in range(len(columns))]
        rows = [list(row) for row in zip(*vectors)] if raw else []
    if not isinstance(columns, list) or not isinstance(rows, list):
        raise ValueError("Table must contain columns and rows lists")
    if any(len(row) != len(columns) for row in rows):
        raise ValueError("Ragged table")
    return {"columns": columns, "rows": rows}


def _null(v):
    return v is None or isinstance(v, float) and math.isnan(v)


def _equal(a, b, normalize_null=False):
    if normalize_null:
        a = 0 if _null(a) else a
        b = 0 if _null(b) else b
    if _null(a) or _null(b):
        return _null(a) and _null(b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(float(a), float(b), abs_tol=TOLERANCE)
    return a == b


def _columns(table, condition_cols=None):
    indexes = condition_cols or list(range(len(table["columns"])))
    if isinstance(indexes, int):
        indexes = [indexes]
    return [[row[i] for row in table["rows"]] for i in indexes]


def official_compare(pred, gold, condition_cols=None, ignore_order=False):
    """Port of compare_pandas_table's comparison, including its permissive rules."""
    def match(a, b):
        a = [0 if _null(v) else v for v in a]
        b = [0 if _null(v) else v for v in b]
        if ignore_order:
            key = lambda v: (v is None, str(v), isinstance(v, (int, float)))
            a, b = sorted(a, key=key), sorted(b, key=key)
        return len(a) == len(b) and all(_equal(x, y, True) for x, y in zip(a, b))
    predicted = _columns(pred)
    return int(all(any(match(g, p) for p in predicted) for g in _columns(gold, condition_cols)))


def _perfect_row_match(a, b, ignore_order):
    if len(a) != len(b):
        return False
    def row_equal(x, y):
        return len(x) == len(y) and all(_equal(i, j) for i, j in zip(x, y))
    if not ignore_order:
        return all(row_equal(x,y) for x,y in zip(a,b))
    # Bipartite matching retains multiplicity, even with tolerant float equality.
    edges = [[j for j,y in enumerate(b) if row_equal(x,y)] for x in a]
    paired = {}
    def augment(i, seen):
        for j in edges[i]:
            if j in seen:
                continue
            seen.add(j)
            if j not in paired or augment(paired[j], seen):
                paired[j] = i
                return True
        return False
    return all(augment(i,set()) for i in sorted(range(len(a)),key=lambda n:len(edges[n])))


def strict_compare(pred, gold, condition_cols=None, ignore_order=False):
    """Return 1/0 or None if column-mapping search exceeds its explicit limit."""
    indexes = condition_cols or list(range(len(gold["columns"])))
    if isinstance(indexes,int):
        indexes=[indexes]
    expected = [[row[i] for i in indexes] for row in gold["rows"]]
    if len(pred["rows"]) != len(expected) or len(pred["columns"]) < len(indexes):
        return 0
    gv, pv = _columns(gold,indexes),_columns(pred)
    candidates = [[i for i,v in enumerate(pv) if _perfect_row_match([[x] for x in g],[[x] for x in v],ignore_order)] for g in gv]
    if any(not c for c in candidates):
        return 0
    searched=[0]
    def visit(mapping):
        if len(mapping) == len(indexes):
            searched[0]+=1
            if searched[0]>2000:
                raise OverflowError("Ambiguous column mapping exceeded 2000 candidates")
            return _perfect_row_match([[r[i] for i in mapping] for r in pred["rows"]],expected,ignore_order)
        for i in candidates[len(mapping)]:
            if i not in mapping and visit(mapping+[i]):
                return True
        return False
    try:
        return int(visit([]))
    except OverflowError:
        return None


def _conditions(config, count):
    cols=config.get("condition_cols")
    if cols in (None,[],[[]],[None]):
        return [[] for _ in range(count)]
    if count>1 and not all(isinstance(c,list) for c in cols):
        return [cols for _ in range(count)]
    if count==1 and (not isinstance(cols,list) or not cols or not isinstance(cols[0],list)):
        return [cols]
    return cols


def evaluate_result(task, result_path):
    """Evaluate a submitted artifact without returning gold content or SQL."""
    report={"task_id":task["task_id"],"official_score":None,"strict_score":None,"status":"missing_gold","reason":None,"evaluator":"stdlib_port_of_pinned_spider2_comparator_v1"}
    try:
        reference=Path(task["eval_ref"])
        if not reference.exists():
            report["reason"]="Missing private evaluator metadata"
            return report
        info=json.loads(reference.read_text())
        golds=[reference.parent/p for p in info["gold_files"]]
        if not golds or any(not p.is_file() for p in golds):
            report["reason"]="Missing public reference results; task is not evaluable"
            return report
        prediction=Path(result_path)
        if not prediction.is_file():
            report.update(status="missing_submission",reason="No submitted result artifact")
            return report
        pred=read_table(prediction)
        conditions=_conditions(info["config"],len(golds)); official=[];strict=[]
        for i,path in enumerate(golds):
            gold=read_table(path); cols=conditions[i]; order=info["config"].get("ignore_order",False)
            official.append(official_compare(pred,gold,cols,order))
            strict.append(strict_compare(pred,gold,cols,order))
        strict_score=1 if 1 in strict else None if None in strict else 0
        report.update(official_score=max(official),strict_score=strict_score,status="scored" if strict_score is not None else "unscorable",reason="Reference result comparison completed" if strict_score is not None else "Ambiguous column mapping limit reached",prediction_sha256=hashlib.sha256(prediction.read_bytes()).hexdigest(),upstream_commit=info.get("upstream_commit"),reference_count=len(golds),row_count=len(pred["rows"]),column_count=len(pred["columns"]))
    except (OSError,ValueError,KeyError,IndexError,csv.Error) as exc:
        report.update(status="error",reason=type(exc).__name__+": "+str(exc))
    return report
