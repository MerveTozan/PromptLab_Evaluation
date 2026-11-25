from __future__ import annotations

import csv
import html
import io
from collections import defaultdict
from pathlib import Path

import streamlit as st
import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout
import logging
from psycopg.types.json import Jsonb
import secrets
import hashlib
import hmac
import re
import streamlit.components.v1 as components
import random
import time

ROOT = Path(__file__).resolve().parent
EXPERIMENTS = {
    "base": {
        "label": "Temel Deney",
        "description": "6 senaryo · 12 görsel · senaryo başına 1 seed",
        "pack": ROOT / "outputs" / "blind" / "reviewer_pack",
    },
    "advanced": {
        "label": "Gelişmiş Deney",
        "description": "3 senaryo · 12 görsel · senaryo başına 2 seed",
        "pack": ROOT / "outputs" / "advanced" / "blind" / "reviewer_pack",
    },
}
RATING_FIELDS = [
    "blind_id", "rater_id", "rating_order", "c1", "c2", "c3", "c4", "c5",
    "visual_quality", "temporal_consistency", "notes",
]
CRITERION_FIELDS = [f"c{i}" for i in range(1, 6)]
browser_identity = components.declare_component("promptlab_browser", path=str(ROOT / "browser_identity"))


def read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader.fieldnames or []), list(reader)


@st.cache_data(show_spinner=False)
def load_pack(experiment_key: str):
    """Yalnizca paylasilabilir anonim pakete erisir."""
    pack = EXPERIMENTS[experiment_key]["pack"]
    images = pack / "images"
    assign_cols, assignments = read_csv(pack / "assignments.csv")
    guide_cols, guide = read_csv(pack / "criteria_guide.csv")

    if not {"blind_id", "scenario_id", "rating_order"}.issubset(assign_cols):
        raise ValueError("assignments.csv sutunlari eksik.")
    if not {"scenario_id", "criterion_id", "criterion_tr"}.issubset(guide_cols):
        raise ValueError("criteria_guide.csv sutunlari eksik.")
    if len(assignments) != 12:
        raise ValueError(f"12 anonim gorsel bekleniyor; bulundu: {len(assignments)}")
    ids = [row["blind_id"] for row in assignments]
    if len(set(ids)) != 12:
        raise ValueError("Anonim kimlikler tekrar ediyor.")
    if any(not x or Path(x).name != x or x in (".", "..") for x in ids):
        raise ValueError("Gecersiz anonim gorsel kimligi.")

    try:
        assignments.sort(key=lambda row: int(row["rating_order"]))
        order = [int(row["rating_order"]) for row in assignments]
    except (ValueError, TypeError) as e:
        raise ValueError("rating_order tam sayi olmali.") from e
    if order != list(range(1, 13)):
        raise ValueError("rating_order 1-12 arasinda benzersiz olmali.")

    groups = defaultdict(list)
    for row in guide:
        groups[row["scenario_id"]].append(row)
    scenarios = set(row["scenario_id"] for row in assignments)
    expected_scenarios = {f"S{i:02d}" for i in (range(1, 7) if experiment_key == "base" else range(7, 10))}
    if scenarios != expected_scenarios or set(groups) != scenarios:
        raise ValueError("Senaryolar secilen deney paketiyle eslesmiyor.")
    if len(guide) != len(scenarios) * 5:
        raise ValueError("Her senaryo icin 5 kriter olmali.")
    criteria = {}
    for scenario in scenarios:
        rows = groups[scenario]
        lookup = {row["criterion_id"].upper(): row["criterion_tr"] for row in rows}
        if len(rows) != 5 or set(lookup) != {f"C{i}" for i in range(1, 6)}:
            raise ValueError(f"{scenario}: C1-C5 kriterleri eksik veya tekrarlanmis.")
        criteria[scenario] = [lookup[f"C{i}"] for i in range(1, 6)]

    paths = {}
    for row in assignments:
        bid = row["blind_id"]
        path = images / f"{bid}.png"
        if not path.is_file():
            raise ValueError(f"Anonim gorsel bulunamadi: {bid}.png")
        paths[bid] = path
    if len(list(images.glob("*.png"))) != 12:
        raise ValueError("Anonim images klasorunde tam 12 PNG olmali.")

    return assignments, criteria, paths


def is_complete(answer: dict) -> bool:
    return all(answer.get(k) in (0, 1) for k in CRITERION_FIELDS) and answer.get("visual_quality") in (1, 2, 3, 4, 5)


def safe_note(value):
    value = str(value)
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) or value.startswith(('\t','\r','\n')) else value


def export_ratings(assignments: list[dict], responses: dict, rater: str) -> bytes:
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=RATING_FIELDS)
    writer.writeheader()
    for item in assignments:
        answer = responses.get(item["blind_id"], {})
        row = {
            "blind_id": item["blind_id"],
            "rater_id": rater,
            "rating_order": item["rating_order"],
            "temporal_consistency": "",  # Statik gorselde puanlanmaz.
            "notes": safe_note(answer.get("notes", "")),
        }
        for key in CRITERION_FIELDS + ["visual_quality"]:
            row[key] = answer.get(key, "")
        writer.writerow(row)
    return out.getvalue().encode("utf-8-sig")


@st.cache_resource(show_spinner=False)
def connection_pool():
    return ConnectionPool(conninfo=st.secrets['DATABASE_URL'], min_size=1,
                          max_size=6, timeout=15, max_idle=120,
                          kwargs={'connect_timeout': 10}, open=True,
                          check=ConnectionPool.check_connection)


def db():
    return connection_pool().connection()


TRANSIENT_ERRORS = (psycopg.OperationalError, psycopg.InterfaceError, PoolTimeout)


def read_rows(query, params, *, single=False):
    # Retry only read-only statements, on a fresh checked-out connection.
    for attempt in range(2):
        try:
            with db() as conn:
                cur = conn.execute(query, params)
                return cur.fetchone() if single else cur.fetchall()
        except TRANSIENT_ERRORS as exc:
            logging.getLogger('promptlab').warning('Read connection failure (%s), attempt %s', type(exc).__name__, attempt+1)
            if attempt:
                raise
            time.sleep(0.2)



@st.cache_data(show_spinner=False, max_entries=48)
def image_bytes(path, modified):
    return Path(path).read_bytes()



def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def ordered_assignments(assignments, order):
    # Eski kayitlarin sirasi degismez; yeni kayitlarin sirasi DB'de saklanir.
    if order is None:
        return assignments
    lookup = {a['blind_id']: a for a in assignments}
    if len(order) != len(lookup) or set(order) != set(lookup):
        raise ValueError('Deney paketi degismis.')
    return [dict(lookup[bid], rating_order=i) for i, bid in enumerate(order, 1)]


def browser_token(identity, group):
    namespace = 'promptlab-v4:' if st.secrets.get('TEST_MODE', False) else 'promptlab-v4-live:'
    return digest(namespace + identity + ':' + group)


def join(identity, group, assignments):
    token = browser_token(identity, group)
    order = [a['blind_id'] for a in assignments]
    random.SystemRandom().shuffle(order)
    with db() as conn:
        conn.execute('INSERT INTO promptlab.participants (token_hash, experiment, rater_id, presentation_order, is_test) VALUES (%s,%s,%s,%s,%s) ON CONFLICT (token_hash) DO NOTHING', (digest(token),group,'P-'+secrets.token_hex(8),Jsonb(order),bool(st.secrets.get('TEST_MODE', False))))
    return token


def statuses(identity):
    started = time.monotonic()
    result = {group: ('new', 0) for group in EXPERIMENTS}
    hashes = [digest(browser_token(identity, group)) for group in EXPERIMENTS]
    rows = read_rows('SELECT experiment, submitted, answers FROM promptlab.participants WHERE token_hash = ANY(%s)', (hashes,))
    for group, submitted, answers in rows:
        if group in result:
            result[group] = ('done' if submitted else 'started', sum(is_complete(a) for a in answers.values()))
    logging.getLogger('promptlab').info('Home status loaded in %.2fs', time.monotonic()-started)
    return result


def navigate(group=None):
    st.query_params.clear()
    if group:
        st.query_params['experiment'] = group
    st.rerun()


def mascot(message, detail='', mood='welcome'):
    st.markdown(f"""<div class="pl-mascot pl-mood-{html.escape(mood)}" role="status"><svg aria-hidden="true" viewBox="0 0 120 110" width="90" height="82"><path class="pl-spark" d="M12 13l3 7 7 3-7 3-3 7-3-7-7-3 7-3z" fill="#c08cf0"/><path class="pl-spark" d="M107 8l2 5 5 2-5 2-2 5-2-5-5-2 5-2z" fill="#e4ae53"/><g class="pl-bob"><ellipse cx="60" cy="100" rx="32" ry="5" fill="#d9c9ee"/><path d="M60 24V12" stroke="#67549b" stroke-width="4"/><circle cx="60" cy="10" r="6" fill="#f5b85b"/><rect x="22" y="25" width="76" height="62" rx="24" fill="#ded5fa" stroke="#67549b" stroke-width="3"/><rect x="32" y="36" width="56" height="39" rx="15" fill="#fffaf4"/><g class="pl-eyes"><circle cx="48" cy="51" r="4" fill="#3c315b"/><circle cx="72" cy="51" r="4" fill="#3c315b"/></g><path d="M53 62 Q60 68 67 62" fill="none" stroke="#3c315b" stroke-width="3" stroke-linecap="round"/><circle cx="39" cy="60" r="4" fill="#f4b5c6"/><circle cx="81" cy="60" r="4" fill="#f4b5c6"/><path class="pl-wave" d="M96 58 Q112 52 111 36" fill="none" stroke="#67549b" stroke-width="7" stroke-linecap="round"/><path d="M23 60 Q9 66 12 77" fill="none" stroke="#67549b" stroke-width="7" stroke-linecap="round"/></g></svg><span class="pl-mood-decoration" aria-hidden="true">{ {"welcome":"♡ ✦ ♡", "start":"✦", "stars":"✦ ★ ✦", "half":"★ ✨ ★", "near":"✦ ✦", "finish":"🎉 ✦ 🎉", "pause":"z Z z", "return":"♡ ✦"}.get(mood, "") }</span><div><strong>{html.escape(message)}</strong><div>{html.escape(detail)}</div></div></div>""", unsafe_allow_html=True)

def confetti():
    pieces = ''.join(f'<i style="--x:{(i*37)%100}%;--delay:{(i%9)*0.11}s;--spin:{180+(i*83)%720}deg;--hue:{(i*59)%360}"></i>' for i in range(42))
    st.markdown('<div class="pl-confetti" aria-hidden="true">'+pieces+'</div>', unsafe_allow_html=True)


def read_participant(token, group):
    return read_rows('SELECT rater_id, answers, submitted, presentation_order FROM promptlab.participants WHERE token_hash=%s AND experiment=%s', (digest(token),group), single=True)


def save(token, group, bid, answer):
    with db() as conn:
        cur = conn.execute('UPDATE promptlab.participants SET answers=jsonb_set(answers, ARRAY[%s]::text[], %s, true) WHERE token_hash=%s AND experiment=%s AND NOT submitted', (bid, Jsonb(answer), digest(token), group))
        if cur.rowcount != 1:
            raise ValueError('Oturum kapalı veya geçersiz.')


def submit(token, group, assignments):
    with db() as conn:
        row = conn.execute('SELECT answers, submitted FROM promptlab.participants WHERE token_hash=%s AND experiment=%s FOR UPDATE', (digest(token),group)).fetchone()
        if not row or not all(is_complete(row[0].get(a['blind_id'], {})) for a in assignments):
            raise ValueError('Tüm görselleri tamamlamalısınız.')
        conn.execute('UPDATE promptlab.participants SET submitted=true WHERE token_hash=%s AND experiment=%s', (digest(token),group))


def admin():
    st.header('Yönetici paneli')
    if not st.session_state.get('admin_ok'):
        with st.form('admin_login'):
            password = st.text_input('Yönetici parolası', type='password')
            if st.form_submit_button('Giriş'):
                if hmac.compare_digest(password.encode(), str(st.secrets['ADMIN_PASSWORD']).encode()):
                    st.session_state.admin_ok = True
                    st.rerun()
                st.error('Parola hatalı.')
        return
    if st.button('Çıkış'):
        st.session_state.admin_ok = False
        st.session_state.pop('issued_codes', None)
        st.rerun()
    import pandas as pd
    include_test = st.checkbox('Deneme kayıtlarını göster', value=False)
    for group in EXPERIMENTS:
        assignments, _, _ = load_pack(group)
        with db() as conn:
            rows = conn.execute('SELECT rater_id, answers, submitted, presentation_order FROM promptlab.participants WHERE experiment=%s AND (%s OR NOT is_test) ORDER BY rater_id',(group,include_test)).fetchall()
        finished = [r for r in rows if r[2] and all(is_complete(r[1].get(a['blind_id'],{})) for a in assignments)]
        st.subheader(EXPERIMENTS[group]['label'])
        cols = st.columns(3)
        cols[0].metric('Başlayan', len(rows))
        cols[1].metric('Tamamlayan', len(finished))
        cols[2].metric('Tamamlama oranı', f'{100*len(finished)/len(rows):.0f}%' if rows else '—')
        st.bar_chart(pd.DataFrame({'Katılımcı':[len(finished),len(rows)-len(finished)]}, index=['Tamamlanan','Devam eden / eksik']))
        out = io.StringIO(newline='')
        writer = csv.DictWriter(out, fieldnames=RATING_FIELDS)
        writer.writeheader()
        ratings = []
        for rid, answers, _, order in finished:
            data = export_ratings(ordered_assignments(assignments,order), answers, rid).decode('utf-8-sig')
            writer.writerows(csv.DictReader(io.StringIO(data)))
            ratings.extend(answers[a['blind_id']] for a in assignments)
        if ratings:
            st.caption('Yalnızca tamamlanan değerlendirmeler; görsel başına bir kayıt.')
            c1,c2 = st.columns(2)
            c1.metric('Ortalama kalite / 5', f"{sum(a['visual_quality'] for a in ratings)/len(ratings):.2f}")
            c1.bar_chart(pd.DataFrame({'Oy sayısı':[sum(a['visual_quality']==i for a in ratings) for i in range(1,6)]},index=[str(i) for i in range(1,6)]))
            c2.caption('Kriter karşılanma oranları (%) — farklı senaryoların kriterleri birlikte')
            c2.bar_chart(pd.DataFrame({'Var (%)':[100*sum(a[k]==1 for a in ratings)/len(ratings) for k in CRITERION_FIELDS]},index=CRITERION_FIELDS))
        st.download_button('Tamamlanan oyları indir', out.getvalue().encode('utf-8-sig'), file_name=f'ratings_online_{group}.csv', mime='text/csv', key=group)


def app():
    st.set_page_config(page_title='PromptLab | Görsel Değerlendirme', page_icon='🖼️', layout='wide', initial_sidebar_state='collapsed')
    st.markdown('''<style>
    .block-container {max-width: 1350px; padding-top: 1.5rem;}
    [data-testid="stRadio"] label:has(input:checked), [data-testid="stRadio"] label:has([aria-checked="true"]) {background: #d1fae5; color: #064e3b !important; border: 2px solid #059669; border-radius: 8px; padding: 5px 9px;}
    [data-testid="stRadio"] label {padding: 5px 9px; border: 2px solid transparent;}
    @media (min-width: 701px) {
      [data-testid="stHorizontalBlock"]:has(.st-key-vote_image) {align-items: flex-start; overflow: visible;}
      [data-testid="stHorizontalBlock"] > [data-testid="stColumn"]:has(.st-key-vote_image) {position: sticky; top: 3.5rem; align-self: flex-start;}
      .st-key-vote_image img {max-height: 75vh; object-fit: contain;}
    }
    @media (max-width: 700px) {
      .block-container {padding: 1rem 0.8rem;}
      [data-testid="stRadio"] label {padding: 2px 5px;}
      [data-testid="stForm"] {padding: .5rem;}
      [data-testid="stVerticalBlock"] {gap: .55rem;}
      [data-testid="stHorizontalBlock"] {flex-wrap: wrap !important;}
      [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {flex: 1 1 100% !important; width: 100% !important; min-width: 0 !important;}
    }
    </style>''', unsafe_allow_html=True)
    st.markdown("""<style>
    .pl-mascot{display:flex;align-items:center;gap:14px;background:#f5efff;color:#41345c;border:1px solid #e3d9f5;border-radius:20px;padding:8px 16px;margin:4px 0 12px;line-height:1.45}
    .pl-mascot strong{font-size:1.15rem}.pl-mascot svg{flex-shrink:0}.pl-bob{animation:plbob 2.6s ease-in-out infinite}.pl-wave{transform-origin:96px 58px;animation:plwave 1.8s ease-in-out infinite}
    .pl-confetti{position:fixed;inset:0;overflow:hidden;pointer-events:none;z-index:9999}
    .pl-confetti i{position:absolute;left:var(--x);top:-20px;width:9px;height:13px;border-radius:2px;background:hsl(var(--hue),75%,60%);opacity:0;animation:plfall 2.6s var(--delay) ease-in forwards}
    @keyframes plfall{0%{opacity:0;transform:translateY(0) rotate(0)}10%{opacity:1}85%{opacity:1}100%{opacity:0;transform:translateY(105vh) rotate(var(--spin))}}
    @media(prefers-reduced-motion:reduce){.pl-confetti{display:none}}
    @keyframes plbob{0%,100%{transform:translateY(0)}50%{transform:translateY(-4px)}}
    @keyframes plwave{0%,100%{transform:rotate(0)}50%{transform:rotate(15deg)}}
    @media(prefers-reduced-motion:reduce){.pl-bob,.pl-wave{animation:none}}
    @media(max-width:700px){.pl-mascot{gap:8px;padding:5px 10px}.pl-mascot svg{width:56px;height:55px}.pl-mascot strong{font-size:1rem}}
    </style>""", unsafe_allow_html=True)
    st.markdown("""<style>
    [data-testid="stAppViewContainer"]{background:radial-gradient(ellipse at 8% 0%,#e9dfff 0%,transparent 34%),radial-gradient(ellipse at 96% 8%,#c9f4ed 0%,transparent 30%),#f8f7fc;color:#29243e;}
    [data-testid="stHeader"]{background:transparent;}
    .block-container{padding-bottom:3rem;}
    .pl-brand{display:flex;align-items:center;gap:14px;margin:0 0 18px;}
    .pl-logo{display:grid;place-items:center;width:52px;height:52px;border-radius:17px;background:linear-gradient(145deg,#7445c9,#a66de7);color:white;font-size:29px;box-shadow:0 5px 14px #7445c92b;}
    .pl-brand-name{font-size:2rem;font-weight:850;letter-spacing:-.06em;color:#322351;line-height:1.1;}
    .pl-tagline{font-size:.85rem;color:#645777;margin-top:5px;}
    .pl-mascot{background:linear-gradient(110deg,#efe5ff,#fff0e5 65%,#e4faf2);border:1px solid #d9c8ef;box-shadow:0 5px 18px #5943840c;border-radius:24px;padding:12px 20px;}
    .pl-mascot strong{color:#402564;font-size:1.25rem;}
    .pl-mascot svg{width:100px;height:86px;}
    .pl-spark{animation:plshine 2.8s ease-in-out infinite;transform-box:fill-box;transform-origin:center;}
    @keyframes plshine{0%,100%{opacity:.45;transform:scale(.8)}50%{opacity:1;transform:scale(1.15)}}
    .pl-eyes{animation:plblink 5s infinite;transform-origin:60px 51px;}
    @keyframes plblink{0%,45%,49%,100%{transform:scaleY(1)}47%{transform:scaleY(.12)}}
    [data-testid="stVerticalBlockBorderWrapper"]:has(.pl-experiment-card){background:#fff;border-radius:22px;box-shadow:0 6px 22px #48336712;}
    .pl-experiment-card{padding:14px 16px 12px;border-radius:16px;min-height:105px;color:#33274c;}
    .pl-base{background:linear-gradient(120deg,#eee4ff,#f8eeff);}
    .pl-advanced{background:linear-gradient(120deg,#d9f7f0,#e9f6ff);}
    .pl-exp-icon{font-size:26px;line-height:1.2;}
    .pl-exp-title{font-size:1.25rem;font-weight:800;margin:4px 0;}
    .pl-exp-desc{font-size:.86rem;color:#4d4562;}
    [data-testid="stForm"]{background:#fff;border:1px solid #ded9e8;border-radius:20px;padding:18px;box-shadow:0 5px 20px #34224c0b;}
    [data-testid="stRadio"] label{border:2px solid #e4e0ec;border-radius:11px;background:#faf9fc;color:#312943;transition:background .12s,border-color .12s;}
    [data-testid="stRadio"] label:has(input:checked),[data-testid="stRadio"] label:has([aria-checked="true"]){background:#e9dfff;border-color:#7850bd;color:#35205d!important;}
    [data-testid="stRadio"] label:has(input:checked) p,[data-testid="stRadio"] label:has([aria-checked="true"]) p{color:#35205d!important;font-weight:700;}
    [data-testid="stRadio"] label:focus-within{outline:2px solid #7850bd;outline-offset:2px;}
    [data-testid="stButton"] button,[data-testid="stFormSubmitButton"] button,[data-testid="stDownloadButton"] button{border-radius:13px;min-height:44px;font-weight:650;}
    button[kind="primary"],button[data-testid="stBaseButton-primary"],button[data-testid="stBaseButton-primaryFormSubmit"]{background:#6940b2!important;color:white!important;border:1px solid #6940b2!important;box-shadow:0 3px 8px #6940b21c;}
    button[kind="primary"]:hover,button[data-testid="stBaseButton-primary"]:hover,button[data-testid="stBaseButton-primaryFormSubmit"]:hover{background:#52318e!important;}
    [data-testid="stProgress"] [role="progressbar"]>div{background:linear-gradient(90deg,#7950c8,#a477de);border-radius:12px;}
    .pl-progress{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px;margin:5px 0 8px;}
    .pl-stat{background:white;border:1px solid #e1dce9;border-radius:14px;padding:10px 13px;}
    .pl-stat small{display:block;color:#60576f;font-size:.77rem;}.pl-stat b{font-size:1.35rem;color:#38275c;font-variant-numeric:tabular-nums;}
    .st-key-vote_image{background:#f4f4f4;border:1px solid #dedede;border-radius:12px;padding:10px;}
    .pl-finish{background:linear-gradient(115deg,#eee5ff,#e0f7ed);color:#33274c;border:1px solid #d9cbe9;border-radius:20px;padding:20px;text-align:center;margin:10px 0;}
    .pl-finish strong{font-size:1.35rem;}
    .pl-mascot{position:relative;overflow:hidden;isolation:isolate;}
    .pl-mood-decoration{position:absolute;right:12px;top:5px;color:#986cc9;font-size:1.1rem;opacity:.55;pointer-events:none;animation:plfloatdecor 2.8s ease-in-out 2;z-index:-1;}
    .pl-mood-half .pl-bob,.pl-mood-finish .pl-bob{animation:pljump .65s ease-in-out 3;}
    .pl-mood-stars .pl-spark,.pl-mood-near .pl-spark{animation:plshine .85s ease-in-out 4;}
    .pl-mood-pause .pl-bob{animation:plsleep 3s ease-in-out 2;}
    .pl-mood-pause .pl-eyes{transform:scaleY(.13);animation:none;}
    .pl-mood-pause .pl-wave{animation:none;}
    .pl-mood-return .pl-wave{animation:plwave .65s ease-in-out 3;}
    .st-key-consent_start button{animation:plglow 1.7s ease-in-out 3;}
    /* The refusal remains clickable, keyboard accessible and stationary on touch. */
    @media(hover:hover) and (pointer:fine){.st-key-consent_later button:hover{animation:plwiggle .48s ease-in-out 1;}}
    @keyframes plwiggle{0%,100%{transform:translateX(0)}25%{transform:translateX(7px)}65%{transform:translateX(-5px)}}
    @keyframes plglow{0%,100%{box-shadow:0 3px 8px #6940b21c}50%{box-shadow:0 0 0 4px #a477de42}}
    @keyframes pljump{0%,100%{transform:translateY(0)}50%{transform:translateY(-8px)}}
    @keyframes plsleep{0%,100%{transform:translateY(0)}50%{transform:translateY(2px)}}
    @keyframes plfloatdecor{0%,100%{transform:translateY(0)}50%{transform:translateY(5px)}}
    @media(prefers-reduced-motion:reduce){.pl-mascot *,.pl-mood-decoration,.st-key-consent_start button,.st-key-consent_later button{animation:none!important;transform:none!important;}}

    @media(max-width:700px){.pl-brand-name{font-size:1.65rem}.pl-logo{width:42px;height:42px;font-size:23px}.pl-mascot{padding:8px 10px;border-radius:16px}.pl-mascot svg{width:62px;height:62px}.pl-mascot strong{font-size:1rem}.pl-stat{padding:8px 6px}.pl-stat b{font-size:1.1rem}.pl-stat small{font-size:.7rem}[data-testid="stForm"]{padding:10px}[data-testid="stRadio"] label{min-height:38px}.st-key-vote_image{padding:5px}.pl-experiment-card{min-height:auto}}
    @media(prefers-reduced-motion:reduce){.pl-spark,.pl-eyes{animation:none!important}*{transition:none!important}}
    </style>""", unsafe_allow_html=True)
    st.markdown('<div class="pl-brand"><div class="pl-logo" aria-hidden="true">✦</div><div><div class="pl-brand-name">PromptLab</div><div class="pl-tagline">Piko ile görsel keşif · Anonim araştırma</div></div></div>', unsafe_allow_html=True)
    if st.query_params.get('admin') == '1':
        admin()
        return
    # Render a welcome immediately, then start the pool without waiting for a connection.
    welcome = st.empty()
    request = st.session_state.setdefault('identity_request', secrets.token_hex(12))
    identity_result = browser_identity(key='browser_identity', request=request, default=None)
    if not isinstance(identity_result, dict) or identity_result.get('request') != request:
        with welcome.container():
            mascot('Merhaba! Ben Piko.', 'Katılım oturumunu hazırlıyorum. Birlikte görselleri keşfedeceğiz!')
            st.info('Bağlantı hazırlanıyor…')
        st.session_state.setdefault('opening_started', time.monotonic())
        connection_pool()  # open=True starts background connection workers; no wait() here.
        if st.button('Bağlantıyı yeniden kontrol et'):
            st.session_state['identity_request'] = secrets.token_hex(12)
            st.rerun()
        return
    if 'opening_started' in st.session_state:
        logging.getLogger('promptlab').info('Browser identity ready in %.2fs', time.monotonic()-st.session_state.pop('opening_started'))
    identity = identity_result.get('id','') if isinstance(identity_result,dict) else ''
    if not re.fullmatch(r'[a-f0-9]{64}', identity):
        st.warning('Tarayıcı kimliği okunamadı. Önce tekrar deneyin. Olmazsa bağlantıyı aynı normal tarayıcıda açın; tarayıcı verilerini silmeyin.')
        if st.button('Kimliği yeniden kontrol et'):
            st.session_state['identity_request'] = secrets.token_hex(12)
            st.rerun()
        return
    if st.secrets.get('TEST_MODE', False):
        st.caption('Deneme modu: yeni kayıtlar araştırma istatistiklerine dahil edilmez.')
    group = st.query_params.get('experiment')
    if group is None:
        with welcome.container():
            mascot('Merhaba! Ben Piko.', 'Deneylerdeki ilerlemeni kontrol ediyorum…')
        state = statuses(identity)
        welcome.empty()
        both = all(s[0]=='done' for s in state.values())
        paused = st.session_state.pop('piko_paused', False)
        returning = any(status == 'started' for status, count in state.values())
        if paused:
            mascot('Piko da küçük bir mola veriyor!', 'Kaydedilen görseller korunuyor. Hazır olduğunda devam edebilirsin.', 'pause')
        elif both:
            mascot('İki deney de tamamlandı, teşekkürler!', 'Katılımın araştırmamıza katkı sağlıyor.', 'finish')
        elif returning:
            mascot('Tekrar hoş geldin!', 'Hazır olduğunda kaldığın yerden devam edebilirsin.', 'return')
        else:
            mascot('Merhaba! Ben Piko.', 'Birlikte iki küçük görsel deneyini tamamlayalım!', 'welcome')
        st.write('Her deneyde 12 görsel var. Katılım gönüllüdür; isim, telefon veya e-posta istemiyoruz. Yanıtlar araştırma için saklanır. Aynı tarayıcıdan her deneye bir kez katılın.')
        for col, key in zip(st.columns(2), EXPERIMENTS):
            with col, st.container(border=True):
                status, count = state[key]
                theme = 'base' if key == 'base' else 'advanced'
                icon = '✨' if key == 'base' else '🚀'
                desc = 'İlk keşif · 12 görsel' if key == 'base' else 'İkinci keşif · 12 görsel'
                st.markdown(f'<div class="pl-experiment-card pl-{theme}"><div class="pl-exp-icon" aria-hidden="true">{icon}</div><div class="pl-exp-title">{html.escape(EXPERIMENTS[key]["label"])}</div><div class="pl-exp-desc">{desc}</div></div>', unsafe_allow_html=True)
                st.progress(min(count,12)/12, text=f'{count}/12 görsel')
                if status=='done': st.success('Tamamlandı ✓')
                else:
                    if st.button('Devam et →' if status=='started' else 'Başla →', key='choose_'+key, width='stretch', type='primary'):
                        navigate(key)
        return
    if group not in EXPERIMENTS:
        st.error('Geçersiz deney bağlantısı.'); return
    assignments, criteria, paths = load_pack(group)
    st.subheader(EXPERIMENTS[group]['label'])
    token = browser_token(identity,group)
    started = time.monotonic()
    participant = read_participant(token, group)
    logging.getLogger('promptlab').info('Experiment status loaded in %.2fs', time.monotonic()-started)
    if participant is None:
        mascot('Hazır mısın?', '12 görsel, her biri için 5 kriter ve bir kalite puanı.')
        st.write('Katılım gönüllüdür. Yanıtlar akademik araştırma için saklanacaktır. İstediğiniz zaman ayrılabilirsiniz. Aynı tarayıcıda her deney için yalnızca bir kez katılınız.')
        if st.button('Evet, gönüllü olarak katılıyorum ✨',type='primary',width='stretch', key='consent_start'):
            join(identity,group,assignments); st.rerun()
        if st.button('Hayır, daha sonra', width='stretch', key='consent_later'):
            st.session_state['piko_paused'] = True
            navigate()
        return
    rid, responses, submitted, order = participant
    assignments = ordered_assignments(assignments, order)
    if submitted:
        other = 'advanced' if group=='base' else 'base'
        other_record = read_participant(browser_token(identity, other), other)
        both = bool(other_record and other_record[2])
        if st.session_state.pop('celebrate_'+rid,False): confetti()
        mascot('İşte bu! İki deney de bitti!' if both else 'Bir deney tamamlandı!', 'Zaman ayırdığın için çok teşekkürler.' if both else 'Bir sonraki durak: '+EXPERIMENTS[other]['label'], 'finish')
        st.markdown('<div class="pl-finish"><strong>✦ '+ ('24 / 24 görsel tamamlandı' if both else '12 / 12 görsel tamamlandı') + ' ✦</strong><div>Yanıtların kaydedildi. Araştırmamıza katkın için teşekkürler!</div></div>', unsafe_allow_html=True)
        if not both and st.button(EXPERIMENTS[other]['label']+' →', type='primary', width='stretch'): navigate(other)
        if st.button('Ana sayfaya dön',width='stretch'): navigate()
        return
    if st.button('← Deneyler', key='back_home'): navigate()
    with st.expander('Ara vermek ister misin?'):
        st.caption('Kaydet ve devam et ile kaydedilen görseller korunur. Aynı tarayıcıdan döndüğünde ilk eksik görselden devam edebilirsin. Henüz kaydetmediğin cevaplar sekme kapanırsa kaybolabilir.')
        if st.button('Ara ver ve ana sayfaya dön', key='pause_'+rid):
            st.session_state.pop(f'index_{rid}', None)
            st.session_state['piko_paused'] = True
            navigate()
    done = sum(is_complete(responses.get(a['blind_id'], {})) for a in assignments)
    remaining = 12-done
    if done == 0: mascot('Başlıyoruz!', 'Her görseli kendi görüşüne göre değerlendir.', 'start')
    elif done == 3: mascot('İlk üç görsel tamamlandı!', 'Piko’dan üç küçük yıldız. Kendi hızında devam et.', 'stars')
    elif done < 6: mascot('Güzel, ilerliyoruz!', f'{done} görseli tamamladın.', 'start')
    elif done == 6: mascot('Yarıya geldik!', 'Altı görsel tamamlandı, altı kaldı.', 'half')
    elif done < 10: mascot('Yarıyı geçtik!', f'{remaining} görsel kaldı.', 'start')
    elif done < 12: mascot('Az kaldı!', f'Son {remaining} görsel.', 'near')
    else: mascot('Son adım!', 'Yanıtlarını gönderebilirsin.', 'near')
    samples = st.session_state.get(f'times_{rid}', [])
    seconds = sum(samples)/len(samples) if samples else 45
    minutes = max(1, round(remaining*seconds/60)) if remaining else 0
    st.progress(done/12, text=f'{done}/12 görsel tamamlandı · {remaining} kaldı')
    st.markdown(f'<div class="pl-progress"><div class="pl-stat"><small>Tamamlanan</small><b>{done}/12</b></div><div class="pl-stat"><small>Kalan görsel</small><b>{remaining}</b></div><div class="pl-stat"><small>Tahmini süre</small><b>~{minutes} dk</b></div></div>', unsafe_allow_html=True)
    if not samples and remaining:
        st.caption('İlk süre tahmini: görsel başına 45 saniye. Süre sınırı yoktur.')
    index_key = f'index_{rid}'
    if index_key not in st.session_state:
        st.session_state[index_key] = next((i for i,a in enumerate(assignments) if not is_complete(responses.get(a['blind_id'], {}))), 12)
    index = st.session_state[index_key]
    if index == 12:
        if done != 12:
            st.session_state[index_key] = next(i for i,a in enumerate(assignments) if not is_complete(responses.get(a['blind_id'], {})))
            st.rerun()
        st.success('12 görseli tamamladınız. Gönderdiğinizde yanıtlar kilitlenecektir.')
        if st.button('Oylarımı gönder', type='primary', width='stretch'):
            submit(token, group, assignments)
            st.session_state['celebrate_'+rid] = True
            st.rerun()
        if st.button('Son görseli düzenle', width='stretch'):
            st.session_state[index_key] = 11; st.rerun()
        return
    item = assignments[index]
    bid = item['blind_id']
    answer = responses.get(bid,{})
    st.write(f'**Görsel {index+1}/12**')
    image_col, question_col = st.columns([1.05, 1], gap='large', vertical_alignment='top')
    timer_key = f'timer_{rid}_{bid}'
    st.session_state.setdefault(timer_key, time.monotonic())
    with image_col:
        with st.container(key='vote_image'):
            st.image(image_bytes(str(paths[bid]), paths[bid].stat().st_mtime_ns), width='stretch', output_format='PNG')
    error_key = f'vote_error_{rid}_{bid}'
    note_key = f'{rid}_{bid}_notes'

    def save_and_advance():
        # Form callback runs BEFORE the next full render, not after it.
        values = {field: st.session_state.get(f'{rid}_{bid}_{field}') for field in CRITERION_FIELDS}
        values['visual_quality'] = st.session_state.get(f'{rid}_{bid}_quality')
        values['notes'] = st.session_state.get(note_key, '')
        if not is_complete(values):
            st.session_state[error_key] = 'Lütfen tüm soruları yanıtlayın.'
            return
        try:
            started = time.monotonic()
            save(token, group, bid, values)
            logging.getLogger('promptlab').info('Vote saved in %.2fs', time.monotonic()-started)
        except Exception as exc:
            logging.getLogger('promptlab').warning('Vote save failed (%s)', type(exc).__name__)
            st.session_state[error_key] = 'Yanıt kaydedilemedi. Seçimleriniz korunuyor; tekrar deneyin.'
            return
        elapsed = time.monotonic()-st.session_state.pop(timer_key, time.monotonic())
        if not is_complete(answer) and 5 <= elapsed <= 180:
            st.session_state.setdefault(f'times_{rid}', []).append(elapsed)
        st.session_state.pop(error_key, None)
        st.session_state[index_key] = index+1

    with question_col, st.form(f'vote_{rid}_{bid}'):
        st.markdown('**Görsel değerlendirme soruları**')
        for i, question in enumerate(criteria[item['scenario_id']],1):
            field = f'c{i}'
            st.radio(question, [1,0], index=([1,0].index(answer[field]) if answer.get(field) in (0,1) else None), format_func=lambda x: 'Var' if x==1 else 'Yok', horizontal=True, key=f'{rid}_{bid}_{field}')
        quality = answer.get('visual_quality')
        st.radio('Görselin genel kalitesi', [1,2,3,4,5], index=quality-1 if quality in range(1,6) else None, horizontal=True, key=f'{rid}_{bid}_quality')
        st.caption('1: Çok düşük · 5: Çok iyi')
        st.text_area('Not (isteğe bağlı; kişisel bilgi yazmayınız)', value=answer.get('notes',''), max_chars=500, key=note_key)
        st.form_submit_button('Kaydet ve devam et', type='primary', width='stretch', on_click=save_and_advance)
        if st.session_state.get(error_key):
            st.warning(st.session_state[error_key])
    if question_col.button('← Önceki görsel', disabled=index==0, width='stretch'):
        st.session_state[index_key] = index-1; st.rerun()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    try:
        app()
    except TRANSIENT_ERRORS as exc:
        logging.getLogger('promptlab').warning('Temporary connection error (%s)', type(exc).__name__)
        mascot('Kısa bir bağlantı molası!', 'Kaydedilmiş cevapların veri tabanında duruyor. Bağlantı geri geldiğinde devam edebilirsin.')
        if st.button('Yeniden bağlan', key='retry_connection', type='primary'):
            st.rerun()
    except Exception as exc:
        logging.getLogger('promptlab').error('Application error (%s)', type(exc).__name__)
        st.error('İşlem tamamlanamadı. Kaydedilmiş ilerlemen korunur. Tekrar deneyebilirsin.')
        if st.button('Tekrar dene', key='retry_application'):
            st.rerun()
