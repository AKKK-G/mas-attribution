"""Private pinned DA-Code metrics plus complete-row and immutable-artifact checks."""
from contextlib import closing
import csv
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile

import hashlib
from ._oracle_spider import read_table
def file_sha256(p):
    h = hashlib.sha256()
    with Path(p).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def write_json(p, d):
    Path(p).write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")

ROOT=Path(__file__).resolve().parents[1]


def _equal(a,b):
    if a is None or b is None:return a is None and b is None
    if isinstance(a,(int,float)) and isinstance(b,(int,float)):return math.isclose(float(a),float(b),abs_tol=.01)
    if isinstance(a,str) and isinstance(b,str):return a.strip().lower()==b.strip().lower()
    return a==b


def _key(x):
    if x is None:return (0,'')
    if isinstance(x,(int,float)):return (1,float(x))
    return (2,str(x).strip().lower())


def strict_csv_compare(pred,gold,condition_cols=None,ignore_order=False):
    """Preserve complete rows and multiplicity, using one-to-one column mapping.

    Unordered rows use deterministic sorting before tolerant equality. This is
    stricter than exhaustive matching in ambiguous near-equal numeric cases.
    """
    indexes=condition_cols or list(range(len(gold['columns'])))
    if isinstance(indexes,int):indexes=[indexes]
    if len(pred['rows'])!=len(gold['rows']) or len(pred['columns'])<len(indexes):return 0
    def vectors_match(a,b):
        if ignore_order:a,b=sorted(a,key=_key),sorted(b,key=_key)
        return len(a)==len(b) and all(_equal(x,y) for x,y in zip(a,b))
    candidates=[]
    for g in indexes:
        gv=[r[g] for r in gold['rows']]
        candidates.append([i for i in range(len(pred['columns'])) if vectors_match(gv,[r[i] for r in pred['rows']])])
    if any(not c for c in candidates):return 0
    expected=[[r[i] for i in indexes] for r in gold['rows']]
    if ignore_order:expected.sort(key=lambda r:tuple(map(_key,r)))
    checked=[0]
    def visit(mapping):
        if len(mapping)==len(indexes):
            checked[0]+=1
            if checked[0]>2000:raise OverflowError('Column mapping search limit.')
            rows=[[r[i] for i in mapping] for r in pred['rows']]
            if ignore_order:rows.sort(key=lambda r:tuple(map(_key,r)))
            return all(all(_equal(x,y) for x,y in zip(a,b)) for a,b in zip(rows,expected))
        return any(visit(mapping+[i]) for i in candidates[len(mapping)] if i not in mapping)
    try:return int(visit([]))
    except OverflowError:return None


def _json_answer(text):
    try:return json.loads(text)
    except (ValueError,TypeError):
        if not isinstance(text,str):return None
        start,end=text.find('{'),text.rfind('}')
        if start>=0 and end>=start:
            try:return json.loads(text[start:end+1])
            except ValueError:pass
    return None


def strict_text_compare(pred,gold,ignore_order=False):
    if isinstance(pred,list) and len(pred)==1:pred=pred[0]
    if isinstance(gold,list) and len(gold)==1:gold=gold[0]
    if isinstance(pred,dict) and isinstance(gold,dict):
        p={str(k).lower().strip():v for k,v in pred.items()};g={str(k).lower().strip():v for k,v in gold.items()}
        return p.keys()==g.keys() and all(strict_text_compare(p[k],g[k],ignore_order) for k in g)
    if isinstance(pred,list) and isinstance(gold,list):
        if len(pred)!=len(gold):return False
        if ignore_order:
            edges=[[j for j,b in enumerate(gold) if strict_text_compare(a,b,ignore_order)] for a in pred];matched={}
            def augment(i,seen):
                for j in edges[i]:
                    if j in seen:continue
                    seen.add(j)
                    if j not in matched or augment(matched[j],seen):matched[j]=i;return True
                return False
            return all(augment(i,set()) for i in range(len(pred)))
        return all(strict_text_compare(a,b,ignore_order) for a,b in zip(pred,gold))
    return _equal(pred,gold)


def _official(kind,prediction,expected,options,python):
    relative, function = {'csv': ('table.py', 'compare_csv'), 'text': ('text.py', 'compare_text'),
                          'sqlite': ('table.py', 'compare_sqlite'),
                          'ml': ('ml_metrics/ml.py', 'compare_ml'),
                          'competition_auc': ('ml_metrics/ml.py', 'compare_competition_ml'),
                          'plot': ('plot_metrics/image.py', 'compare_image')}[kind]
    module=ROOT/'data/dacode/upstream'/relative
    if not module.is_file():raise ValueError('Pinned upstream metric source is missing.')
    uses_ml_package = kind in ('ml', 'competition_auc')
    if uses_ml_package:
        pinned = json.loads((module.parent/'checksums.json').read_text())
        hashes = {entry['path']: entry['sha256'] for entry in pinned['files']}
        for path in ('ml.py', 'script/ml_script.py'):
            if file_sha256(module.parent/path) != hashes[path]:
                raise ValueError('Pinned DA-Code prediction metric source hash mismatch.')
    if kind == 'plot':
        checksums = json.loads((module.parent/'checksums.json').read_text())
        expected_sha = next(row['sha256'] for row in checksums['files'] if row['path'] == module.name)
        if file_sha256(module) != expected_sha:
            raise ValueError('Pinned DA-Code plot metric source hash mismatch.')
    # Trusted metric only: this process never runs generated agent code.
    wrapper='''import contextlib,importlib.util,io,json,sys
p=json.load(open(sys.argv[1]));s=importlib.util.spec_from_file_location('pinned_dacode_metric',p['module'],submodule_search_locations=p['package_paths']);m=importlib.util.module_from_spec(s);sys.modules[s.name]=m;s.loader.exec_module(m)
if p['function']=='compare_image':
 import math, os, numpy as np
 from PIL import Image
 for path in p['prediction']+p['expected']:
  if path.lower().endswith(('.png','.jpg')):
   with Image.open(path) as im:
    if math.prod(im.size)>16000000: raise ValueError('Plot image too large')
  if path.endswith('.npy'):
   with open(path,'rb') as f:
    version=np.lib.format.read_magic(f)
    if version==(1,0): shape, order, dtype=np.lib.format.read_array_header_1_0(f)
    elif version==(2,0): shape, order, dtype=np.lib.format.read_array_header_2_0(f)
    else: raise ValueError('Unsupported numerical plot header')
    if dtype.hasobject or dtype.kind not in 'fiu' or not 1<=len(shape)<=2 or math.prod(shape)*dtype.itemsize!=os.fstat(f.fileno()).st_size-f.tell():
     raise ValueError('Plot is not a bounded numeric array')
 load=np.load
 def numeric_load(path, **kw): return load(path, **{**kw,'allow_pickle':False})
 np.load=numeric_load
with contextlib.redirect_stdout(io.StringIO()):
 v=getattr(m,p['function'])(p['prediction'],p['expected'],**p['options'])
if p['function']=='compare_image':
 data=[next(x for x in side if x.endswith('.npy')) for side in (p['prediction'],p['expected'])]
 meta=[next(x for x in side if x.endswith('.json')) for side in (p['prediction'],p['expected'])]
 actual, expected = (np.load(path) for path in data)
 measured=actual.size>0 and actual.shape==expected.shape
 if measured:
  if p['plot_type']=='scatter' and actual.ndim==2:
   actual,expected=(array[np.lexsort(array.T[::-1])] for array in (actual,expected))
  measured=bool(np.allclose(actual,expected,atol=1e-2,equal_nan=True))
 info, details = m.ImageTest.test_info(*meta,fig_keys=p['options'].get('keys'))
 payload={'score':v['score'],'shape':list(actual.shape),'plot_data_and_metadata':bool(measured and info==1),
          'chart_data_match':bool(measured),'chart_metadata_matches':{k:bool(value) for k,value in details.items()}}
else: payload={'score':v.get('score') if isinstance(v,dict) else v}
print(json.dumps(payload,allow_nan=False))
'''
    opts = dict(options)
    payload={'module':str(module),'function':function,'package_paths':[str(module.parent)] if uses_ml_package else None,
             'prediction':prediction,'expected':expected,'options':opts}
    if kind == 'plot':
        payload['plot_type'] = opts.pop('plot_type')
    with tempfile.TemporaryDirectory(prefix='dacode-private-eval-') as tmp:
        path=Path(tmp)/'args.json';path.write_text(json.dumps(payload))
        result=subprocess.run([str(python),'-I','-B','-c',wrapper,str(path)],capture_output=True,timeout=60,
                 env={'PATH':str(Path(python).parent),'LANG':'en_US.UTF-8','OPENBLAS_NUM_THREADS':'1'})
        if result.returncode!=0:raise ValueError('Pinned upstream metric failed.')
        parsed = json.loads(result.stdout)
        return (parsed if kind == 'plot' else parsed['score']), file_sha256(module)


def evaluate_ml_result(info, run_dir, result_meta, python):
    """Use the pinned F1/R² threshold and independently verify the prediction contract."""
    config = info['upstream_config']
    metric_config = config['config']
    metric = metric_config['metric']
    task_type = metric_config['type']
    bounds = (metric_config['lower_bound'], metric_config['upper_bound'])
    native = (config['func'] == ['compare_ml']
              and ((metric == 'r2' and task_type == 'regression')
                   or (metric == 'f1' and task_type in ('binary classification', 'multi classification'))))
    competition_auc = (config['func'] == ['compare_competition_ml'] and metric == 'roc_auc_score'
                       and task_type == 'binary classification')
    if (not (native or competition_auc) or not all(math.isfinite(bound) for bound in bounds)
            or not bounds[0] < bounds[1]):
        raise ValueError('Unsupported DA-Code prediction metric or scale.')
    report = {'evaluator': 'pinned_dacode_ml_threshold_and_output_contract_v1', 'metric': metric,
              'status': 'scored', 'official_score': 0, 'strict_score': 0,
              'metric_lower_bound': bounds[0], 'metric_upper_bound': bounds[1]}
    entry = result_meta.get('outputs', {}).get(info['output_filename'])
    if not entry:
        return {**report, 'reason': 'Required prediction CSV was not produced.'}
    prediction = Path(run_dir) / entry['path']
    expected = Path(info['reference_path'])
    if (prediction.is_symlink() or not prediction.is_file() or file_sha256(prediction) != entry['sha256']
            or expected.is_symlink() or not expected.is_file()
            or file_sha256(expected) != info['reference_sha256']):
        raise ValueError('Prediction or private reference artifact hash mismatch.')
    with prediction.open(encoding='utf-8-sig', newline='') as pred_file, expected.open(encoding='utf-8-sig', newline='') as gold_file:
        predicted = list(csv.reader(pred_file, strict=True))
        reference = list(csv.reader(gold_file, strict=True))
    if len(reference) < 2 or not reference[0] or any(len(row) != len(reference[0]) for row in reference[1:]):
        raise ValueError('Private prediction reference must have a header and rows.')
    columns, rows = (predicted[0], predicted[1:]) if predicted else ([], [])
    report.update(row_count=len(rows), column_count=len(columns), prediction_sha256=entry['sha256'])
    contract = info.get('prediction_contract', {})
    required_columns = contract.get('columns')
    ids = contract.get('id_columns', [])
    if ids and (not required_columns or not all(column in required_columns and column in reference[0] for column in ids)):
        raise ValueError('Unproven identifier columns in the prediction contract.')
    if (not columns or len(set(columns)) != len(columns) or any(not column.strip() for column in columns)
            or (required_columns is not None and columns != required_columns)
            or any(len(row) != len(columns) for row in rows) or len(predicted) != len(reference)):
        return {**report, 'reason': 'Prediction CSV does not match the required columns or number of rows.'}
    if any([row[columns.index(column)] for row in rows] != [row[reference[0].index(column)] for row in reference[1:]]
           for column in ids):
        return {**report, 'reason': 'Prediction identifier sequence does not match the test-row contract.'}
    options = {**(config.get('options') or [{}])[0], 'config': metric_config, 'scale': True, 'n_jobs': 1}
    score, source_hash = _official('competition_auc' if competition_auc else 'ml', str(prediction), str(expected), options, python)
    if not isinstance(score, (int, float)) or not math.isfinite(score) or not 0 <= score <= 1:
        raise ValueError('Pinned DA-Code metric returned an invalid scaled score.')
    return {**report, 'official_score': score, 'strict_score': int(score == 1),
            'upstream_metric_sha256': source_hash, 'reason': 'Prediction contract and pinned DA-Code threshold checked.'}


def _database_tables(connection):
    return [name for name, in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND rootpage > 0 AND name NOT GLOB 'sqlite_*'")]


def evaluate_sqlite_result(info, run_dir, result_meta, python):
    """Score SQLite deliverables without letting the official scratch files alter evidence."""
    report = {'status': 'scored', 'official_score': 0, 'strict_score': 0,
              'evaluator': 'pinned_dacode_sqlite_and_full_tables_v1'}
    entry = result_meta.get('outputs', {}).get(info['output_filename'])
    if not entry:
        return {**report, 'reason': 'Required SQLite database was not produced.'}
    prediction = Path(run_dir) / entry['path']
    reference = Path(info['reference_path'])
    if (prediction.is_symlink() or not prediction.is_file() or file_sha256(prediction) != entry['sha256']
            or reference.is_symlink() or not reference.is_file()
            or file_sha256(reference) != info['reference_sha256']):
        raise ValueError('SQLite prediction or reference hash mismatch.')
    config = info['upstream_config']
    if config['func'] != ['compare_sqlite']:
        raise ValueError('Incorrect upstream SQLite evaluator.')
    options = (config.get('options') or [{}])[0]
    counts = {}
    full_checks = []
    with closing(sqlite3.connect(reference.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as gold:
        gold.execute('PRAGMA trusted_schema=OFF')
        gold_tables = _database_tables(gold)
        names = options.get('condition_tabs') or gold_tables
        names_folded = {name.casefold() for name in names}
        if (not names or not names_folded <= {name.casefold() for name in gold_tables}
                or any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name) for name in names)):
            raise ValueError('Reference has no verifiable ordinary SQLite tables.')
        orders = options.get('ignore_order', [False] * len(names))
        masks = options.get('condition_cols', [[]] * len(names))
        if len(orders) != len(names) or len(masks) != len(names):
            raise ValueError('Upstream comparison options do not align with SQLite tables.')
        try:
            with closing(sqlite3.connect(prediction.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as pred:
                pred.execute('PRAGMA trusted_schema=OFF')
                pred_tables = _database_tables(pred)
                if not names_folded <= {name.casefold() for name in pred_tables}:
                    return {**report, 'reason': 'A required SQLite table is missing.'}
                for name, indexes, ignore_order in zip(names, masks, orders):
                    query = f'SELECT * FROM "{name}"'
                    actual, expected = pred.execute(query), gold.execute(query)
                    columns = [field[0] for field in actual.description]
                    wanted = [field[0] for field in expected.description]
                    observed_rows, expected_rows = actual.fetchall(), expected.fetchall()
                    counts[name] = {'rows': len(observed_rows), 'columns': len(columns)}
                    if ([name.casefold() for name in columns] != [name.casefold() for name in wanted]
                            or len(observed_rows) != len(expected_rows)):
                        full_checks.append(False)
                        continue
                    indexes = indexes or range(len(wanted))
                    observed = [tuple(row[i] for i in indexes) for row in observed_rows]
                    expected = [tuple(row[i] for i in indexes) for row in expected_rows]
                    if ignore_order:
                        sort_key = lambda row: tuple(map(_key, row))
                        observed.sort(key=sort_key)
                        expected.sort(key=sort_key)
                    full_checks.append(all(all(_equal(a, b) for a, b in zip(left, right))
                                           for left, right in zip(observed, expected)))
        except sqlite3.DatabaseError:
            return {**report, 'reason': 'The submitted SQLite database cannot be read.'}
    with tempfile.TemporaryDirectory(prefix='dacode-sqlite-metric-') as tmp:
        root = Path(tmp)
        paths = []
        for source, side in ((prediction, 'prediction'), (reference, 'reference')):
            path = root / side / 'result.sqlite'
            path.parent.mkdir()
            shutil.copyfile(source, path)
            paths.append(str(path))
        score, source_hash = _official('sqlite', *paths, {**options, 'condition_tabs': names}, python)
    return {**report, 'official_score': score or 0, 'strict_score': int(score == 1 and all(full_checks)),
            'table_counts': counts, 'prediction_sha256': entry['sha256'],
            'upstream_metric_sha256': source_hash, 'reason': 'Official metric and complete SQLite tables checked.'}


def evaluate_multiple_csv_results(info, run_dir, result_meta, python):
    config = info['upstream_config']
    required = []
    for item in config['result']:
        files = item['file']
        if not isinstance(files, list) or len(files) != 1 or not files[0].endswith('.csv'):
            raise ValueError('Unsupported multi-output CSV reference layout.')
        required.append(files[0])
    if len(set(required)) != len(required) or config.get('conj', 'avg') != 'avg':
        raise ValueError('Unsupported multi-output aggregation.')
    options = config.get('options') or [{}]
    if len(options) == 1:
        options = options * len(required)
    if len(options) != len(required):
        raise ValueError('Per-output rules do not align with required files.')
    hashes = {item['name']: item['sha256'] for item in info['gold_files']}
    scores = {}
    for name, rule in zip(required, options):
        entry = result_meta.get('outputs', {}).get(name)
        if entry is None:
            scores[name] = {'official_score': 0, 'row_check_score': 0, 'reason': 'Required file is missing.'}
            continue
        prediction = Path(run_dir) / entry['path']
        reference = Path(info['gold_dir']) / name
        if (prediction.is_symlink() or not prediction.is_file() or file_sha256(prediction) != entry['sha256']
                or reference.is_symlink() or file_sha256(reference) != hashes[name]):
            raise ValueError('Multi-output prediction or reference hash mismatch.')
        score, metric_hash = _official('csv', str(prediction), str(reference), rule, python)
        rows = read_table(prediction)
        expected = read_table(reference)
        checked = strict_csv_compare(rows, expected, rule.get('condition_cols'), rule.get('ignore_order', False))
        scores[name] = {'official_score': score or 0, 'row_check_score': checked,
                        'row_count': len(rows['rows']), 'column_count': len(rows['columns']),
                        'prediction_sha256': entry['sha256'], 'upstream_metric_sha256': metric_hash}
    official = sum(item['official_score'] for item in scores.values()) / len(required)
    strict = all(item['official_score'] == 1 and item['row_check_score'] == 1 for item in scores.values())
    uncertain = any(item['row_check_score'] is None for item in scores.values())
    return {'status': 'unscorable' if uncertain else 'scored', 'official_score': official,
            'strict_score': None if uncertain else int(strict), 'output_evaluations': scores,
            'evaluator': 'pinned_dacode_rules_and_required_csv_outputs_v1',
            'reason': 'Each expected output was matched by filename and evaluated separately.'}


def evaluate_plot_result(info, run_dir, result_meta, python):
    report = {'status': 'scored', 'official_score': 0, 'strict_score': 0,
              'evaluator': 'pinned_dacode_plot_metric_and_numeric_artifacts_v1'}
    cfg = info['upstream_config']
    names = [info['output_filename'], 'dabench/plot.json', 'dabench/result.npy']
    outputs = result_meta.get('outputs', {})
    if not all(name in outputs for name in names):
        return {**report, 'reason': 'Required image or captured chart data is missing.'}
    predicted_paths = []
    reference_paths = []
    refs = info['reference_artifacts']
    for name, role in zip(names, ('image', 'json', 'npy')):
        entry = outputs[name]
        predicted = Path(run_dir) / entry['path']
        gold = refs[role]
        reference = Path(gold['path'])
        if (predicted.is_symlink() or reference.is_symlink() or file_sha256(predicted) != entry['sha256']
                or file_sha256(reference) != gold['sha256']):
            raise ValueError('Chart output or reference hash mismatch.')
        predicted_paths.append(predicted)
        reference_paths.append(str(reference))
    options = {**(cfg.get('options') or [{}])[0], 'plot_type': cfg['config']['type']}
    with tempfile.TemporaryDirectory(prefix='dacode-plot-eval-') as tmp:
        image = Path(tmp) / info['output_filename']
        shutil.copyfile(predicted_paths[0], image)
        score, metric_hash = _official('plot', [str(image), *map(str, predicted_paths[1:])], reference_paths, options, python)
    shape = score['shape']
    return {**report, 'official_score': score['score'],
            'strict_score': int(score['score'] == 1 and score['plot_data_and_metadata']),
            'row_count': shape[0] if shape else 0, 'column_count': shape[-1] if len(shape)>1 else 1,
            'plot_data_count': math.prod(shape) if shape else 0,
            'chart_data_match': score['chart_data_match'], 'chart_metadata_matches': score['chart_metadata_matches'],
            'upstream_metric_sha256': metric_hash, 'reason': 'Image, ordered numeric data and chart metadata were checked.'}


def evaluate_file_result(task,run_dir,result_meta,*,answer='',python=None):
    report={'task_id':task['task_id'],'official_score':None,'strict_score':None,'status':'unscorable',
            'evaluator':'pinned_dacode_rules_plus_complete_row_checks_v1'}
    python=Path(python or ROOT/'.venv/bin/python').absolute()
    try:
        info=json.loads(Path(task['eval_ref']).read_text());kind=info['kind']
        special_evaluation = {'ml': evaluate_ml_result, 'sqlite': evaluate_sqlite_result, 'plot': evaluate_plot_result}.get(kind)
        if special_evaluation:
            if result_meta.get('exit_code') != 0 or result_meta.get('timed_out'):
                report.update(status='scored',official_score=0,strict_score=0,reason='Submitted script did not finish successfully.')
                return report
            return {**report, **special_evaluation(info, run_dir, result_meta, python), 'upstream_commit': info.get('commit')}
        config=info.get('upstream_config',info['config'])
        if kind not in ('csv','text') or config.get('func')!=['compare_csv' if kind=='csv' else 'compare_text']:
            report['reason']='Only single compare_csv/compare_text metrics are supported.';return report
        if len(config.get('result',[{}])[0].get('file',[]))>1:
            report['reason']='Multiple required outputs are not supported by this adapter.';return report
        options=(config.get('options') or [{}])[0]
        if result_meta.get('exit_code')!=0 or result_meta.get('timed_out'):
            report.update(status='scored',official_score=0,strict_score=0,reason='Submitted script did not finish successfully.');return report
        if kind == 'csv' and len(config['result']) > 1:
            return {**report, **evaluate_multiple_csv_results(info, run_dir, result_meta, python),
                    'upstream_commit': info.get('commit')}
        name=info.get('output_filename','result.csv' if kind=='csv' else 'result.json')
        entry=result_meta.get('outputs',{}).get(name);prediction=None
        if entry:
            prediction=Path(run_dir)/entry['path']
            if prediction.is_symlink() or not prediction.is_file() or file_sha256(prediction)!=entry['sha256']:
                raise ValueError('Prediction artifact hash mismatch.')
        if kind=='csv':
            if prediction is None:
                report.update(status='scored',official_score=0,strict_score=0,reason='Required CSV output was not produced.');return report
            golds=[Path(info['gold_dir'])/f['name'] for f in info.get('gold_files',[]) if f['name'].lower().endswith('.csv')]
            if not golds:golds=[Path(info['reference_path'])]
            official=[];strict=[];hashes=[];pred=read_table(prediction)
            for gold in golds:
                score,sha=_official(kind,str(prediction),str(gold),options,python);official.append(score or 0);hashes.append(sha)
                strict.append(strict_csv_compare(pred,read_table(gold),options.get('condition_cols'),options.get('ignore_order',False)))
            s=1 if 1 in strict else None if None in strict else 0;off=max(official)
            report.update(status='scored' if s is not None else 'unscorable',official_score=off,
                          strict_score=int(off>=1 and s==1) if s is not None else None,row_check_score=s,
                          row_count=len(pred['rows']),column_count=len(pred['columns']),
                          prediction_sha256=file_sha256(prediction),upstream_metric_sha256=hashes[0])
        else:
            text=prediction.read_text() if prediction is not None else answer
            if not text and result_meta.get('stdout',{}).get('path'):text=(Path(run_dir)/result_meta['stdout']['path']).read_text()
            pred=_json_answer(text);expected=config.get('result',[{}])[0].get('number')
            if expected is None:expected=json.loads(Path(info['reference_path']).read_text())
            official,sha=_official(kind,text,expected,options,python)
            alternatives=expected if isinstance(expected,list) else [expected]
            strict=pred is not None and any(strict_text_compare(pred,g,options.get('ignore_order',False)) for g in alternatives)
            report.update(status='scored',official_score=official or 0,strict_score=int((official or 0)>=1 and strict),
                          row_check_score=int(strict),upstream_metric_sha256=sha)
        report.update(reason='Pinned upstream metric and complete artifact checks finished.',upstream_commit=info.get('commit'))
    except (OSError,ValueError,KeyError,IndexError,csv.Error,sqlite3.DatabaseError,subprocess.SubprocessError) as error:
        report.update(status='unscorable',reason=type(error).__name__)
    return report


def assess_file_run(task,run_dir,*,python=None):
    run_dir=Path(run_dir)
    try:state=json.loads((run_dir/'state_snapshot.json').read_text());engine=json.loads((run_dir/'engine_state.json').read_text())
    except (OSError,ValueError):
        audit={'task_id':task['task_id'],'outcome':'infrastructure_failure','reason':'Missing file runtime/engine state.'};write_json(run_dir/'evaluation.json',audit);return audit
    submission=state.get('submission');versions={}
    for version,meta in state.get('result_versions',{}).items():
        versions[version]={'script_version':meta['script_version'],'artifact':meta,
            **evaluate_file_result(task,run_dir,meta,answer=submission.get('answer','') if submission and submission.get('result_version')==version else '',python=python)}
    final=versions.get(submission.get('result_version'),{}) if submission else {}
    if engine['status']!='submitted' or not final:outcome='infrastructure_failure' if engine['status']=='runtime_error' else 'incomplete'
    elif final.get('strict_score') not in (0,1) or final.get('status')!='scored':outcome='unscorable'
    else:outcome='success' if final['strict_score']==1 else 'failure'
    audit={'task_id':task['task_id'],'outcome':outcome,'run_status':engine['status'],'submission':submission,
           'final_evaluation':final,'version_evaluations':versions,'repairs_requested':engine.get('repairs',0),
           'E':{'status':'not_assessed'},'R':{'status':'not_assessed'}}
    write_json(run_dir/'evaluation.json',audit);return audit
