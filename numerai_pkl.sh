#!/bin/bash
# Package the numerai leader as a Python 3.12 pickle for a manual model upload on
# numer.ai. Runs on the HOST, against the running container named in .containername.
#
#   ./numerai_pkl.sh [-o out.pkl] [--fit] [--official] [strategy | genome-hash | template]
#
# With no argument it packages the promoted leader (/opt/live_strategy.json, the genome
# that 6sr_evolved submits). The model is the daemon's own prefit live model for that
# genome (numerai_engine.live_model_path), so the pickle predicts what the slot submits;
# --fit fits one in the container first if there is none (~15 min, under the daemon's
# heavy lock). The pickle is built and checked in .numerai_pkl_venv: host python3.12 with
# the libraries pinned to numerai-predict's py3.12 image, because the container is
# Python 3.14 and its pickles will not load on 3.12. --official also runs the result
# through that image itself (ghcr.io/numerai/numerai_predict_py_3_12, a multi-GB pull).
#
# Default output: numerai_pkl/<strategy>_<genome>_py312.pkl (gitignored).
set -euo pipefail
cd "$(dirname "$0")"

OUT= FIT=0 OFFICIAL=0 SPEC=
while [ $# -gt 0 ]; do
    case "$1" in
        -o) OUT=$2; shift 2 ;;
        --fit) FIT=1; shift ;;
        --official) OFFICIAL=1; shift ;;
        -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        -*) echo "unknown option $1" >&2; exit 2 ;;
        *) SPEC=$1; shift ;;
    esac
done

C=$(cat .containername)
dx() { docker exec -i -w /opt/tools "$C" "$@"; }

# numerai-predict py3.12 image versions, from
# https://github.com/numerai/numerai-predict/blob/master/py3.12/requirements.txt
PINS="numpy==2.1.3 pandas==2.3.1 scipy==1.16.0 scikit-learn==1.6.1 lightgbm==4.5.0
xgboost==3.0.2 catboost==1.2.8 cloudpickle==3.1.1 pyarrow==18.1.0"
VENV=.numerai_pkl_venv
if [ "$(cat $VENV/pins 2>/dev/null)" != "$PINS" ]; then
    echo "building $VENV (python3.12, numerai-predict's versions)"
    rm -rf "$VENV"
    python3.12 -m venv "$VENV"
    "$VENV/bin/pip" install -q --upgrade pip
    "$VENV/bin/pip" install -q $PINS
    echo "$PINS" > "$VENV/pins"
fi

# Which genome, and where its live model and a comparison round are. The newest round
# directory holding both live.parquet and the daemon's predictions for this genome is the
# comparison; failing that, the newest live.parquet is still used to check the contract.
META=$(dx /opt/agents/venv/bin/python - "$SPEC" "$FIT" <<'EOF'
import json, sys
import numerai_engine as e
spec, fit = sys.argv[1], sys.argv[2] == '1'
if spec:
    name, h = spec, e._resolve_genome(spec)
else:
    p = e.promoted()
    if p is None:
        live = e._read_json(e.LIVE_STRATEGY_FILE) or {}
        if not live.get('name'):
            sys.exit('no leader in /opt/live_strategy.json; name a strategy')
        print(f'WARNING: {live["name"]} has no live.flag (halted?); packaging it anyway',
              file=sys.stderr)
        p = (live['name'], e.STRATEGIES_DIR / live['name'])
    name, h = p[0], e.snapshot(p[1])
mp = e.live_model_path(h)
if not mp.exists():
    if not fit:
        sys.exit(f'no prefit live model for {h} at {mp}; rerun with --fit to fit one '
                 f'(~15 min), or wait for the daemon\'s prefit_slate')
    print(f'fitting the live model for {h} in the container ...', file=sys.stderr)
    with e._heavy_lock():
        good, detail, out = e.run_child(h, 'live', save_model=True)
        try:
            if not (good and e._keep_live_model(h, out, detail)):
                sys.exit(f'live fit failed: {detail.get("reason") or detail}')
        finally:
            e.shutil.rmtree(out, ignore_errors=True)
rounds = sorted((d for d in e.LIVE_DIR.iterdir() if d.name.isdigit()
                 and (d / 'live.parquet').exists()), key=lambda d: int(d.name))
ref = [d for d in rounds if (d / f'pred_{h}.npy').exists()]
rd = (ref or rounds or [None])[-1]
refpath = str(rd / f'pred_{h}.npy') if ref else None
if rd is not None and not ref:
    # No round predicted with this genome yet: the daemon's own predict path on the
    # newest round's features, written outside its cache.
    _, X = e._live_features(int(rd.name))
    good, detail, out = e.run_child(h, 'live', live_X=X, model_path=mp)
    try:
        if good:
            refpath = f'/tmp/numerai_pkl_ref_{h}.npy'
            e.shutil.copy(out / 'pred_live.npy', refpath)
        else:
            print(f'reference predict failed: {detail.get("reason")}', file=sys.stderr)
    finally:
        e.shutil.rmtree(out, ignore_errors=True)
print(json.dumps({'name': name, 'genome': h, 'model': str(mp),
                  'features': e.manifest()['features'], 'live_era': e.LIVE_ERA,
                  'round': rd and rd.name, 'live': rd and str(rd / 'live.parquet'),
                  'ref': refpath}))
EOF
)
field() { python3 -c 'import json,sys; v=json.load(sys.stdin)[sys.argv[1]]; print("" if v is None else v)' "$1" <<<"$META"; }
NAME=$(field name) H=$(field genome)
echo "packaging $NAME (genome $H)"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
mkdir "$WORK/genome"
printf '%s' "$META" > "$WORK/meta.json"
dx tar -C "/opt/numerai_data/genomes/$H" -c . | tar -C "$WORK/genome" -x
dx cat "$(field model)" > "$WORK/model.pkl"
if [ -n "$(field live)" ]; then
    dx cat "$(field live)" > "$WORK/live.parquet"
    REF=$(field ref)
    if [ -n "$REF" ]; then
        dx cat "$REF" > "$WORK/ref.npy"
        case "$REF" in /tmp/*) dx rm -f "$REF" ;; esac
    fi
fi

[ -n "$OUT" ] || { mkdir -p numerai_pkl; OUT="numerai_pkl/${NAME}_${H}_py312.pkl"; }
"$VENV/bin/python" -I numerai_pkl.py pack "$WORK" "$OUT"
# -I from an empty directory: nothing of the genome or this repo is importable.
OUT=$(realpath "$OUT") PK=$(realpath numerai_pkl.py)
mkdir "$WORK/empty"
( cd "$WORK/empty" && "$OLDPWD/$VENV/bin/python" -I "$PK" verify "$WORK" "$OUT" )
[ -n "$(field round)" ] && echo "(checked on round $(field round)'s live features)"

if [ "$OFFICIAL" = 1 ]; then
    echo "running numerai-predict's own py3.12 image on it"
    docker run --rm -v "$OUT:/m/model.pkl:ro" -v "$WORK:/w:ro" \
        ghcr.io/numerai/numerai_predict_py_3_12:latest --debug --model /m/model.pkl \
        $( [ -f "$WORK/live.parquet" ] && echo --dataset /w/live.parquet ) \
        | tail -5
fi
echo "ready to upload: $OUT"
