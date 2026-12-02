"""PromptLab KISA V4 — 14 görsel, otomatik PostgreSQL kaydı.

python promptlab_evaluation_short_v4.py --check
python -m streamlit run promptlab_evaluation_short_v4.py

Önce SQL kurulumunu Supabase SQL Editor'da çalıştırın.
DATABASE_URL Streamlit secrets veya ortam değişkeninde bulunmalıdır.
Yalnızca anonim reviewer_pack dosyalarını yayınlayın.
"""
from __future__ import annotations

import csv
import html
import math
import os
import sys
import uuid
from collections import defaultdict
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent

load_dotenv(ROOT / ".env")
EXPERIMENTS = {
    "base": {
        "label": "Temel Deney",
        "description": "8 anonim görsel · her görsel için 6 kısa soru",
        "count": 8,
        "scenarios": {"S01", "S02", "S03", "S04"},
        "pack": ROOT / "outputs" / "short_review" / "base" / "reviewer_pack",
        "theme": "🌿",
    },
    "advanced": {
        "label": "Gelişmiş Deney",
        "description": "6 anonim görsel · her görsel için 6 kısa soru",
        "count": 6,
        "scenarios": {"S07", "S08", "S09"},
        "pack": ROOT / "outputs" / "short_review" / "advanced" / "reviewer_pack",
        "theme": "✨",
    },
}
CRITERION_FIELDS = [f"c{i}" for i in range(1, 6)]
QUALITY_LABELS = {
    1: "1 / 5 · Çok düşük",
    2: "2 / 5 · Düşük",
    3: "3 / 5 · Orta",
    4: "4 / 5 · İyi",
    5: "5 / 5 · Çok iyi",
}


def read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader.fieldnames or []), list(reader)


def load_pack(experiment_key: str):
    pack = EXPERIMENTS[experiment_key]["pack"]
    expected_count = EXPERIMENTS[experiment_key]["count"]
    images = pack / "images"
    assign_cols, assignments = read_csv(pack / "assignments.csv")
    guide_cols, guide = read_csv(pack / "criteria_guide.csv")

    if not {"blind_id", "scenario_id", "rating_order"}.issubset(assign_cols):
        raise ValueError("assignments.csv sutunlari eksik.")
    if not {"scenario_id", "criterion_id", "criterion_tr"}.issubset(guide_cols):
        raise ValueError("criteria_guide.csv sutunlari eksik.")
    if len(assignments) != expected_count:
        raise ValueError(f"{expected_count} anonim gorsel bekleniyor; bulundu: {len(assignments)}")

    ids = [row["blind_id"] for row in assignments]
    if len(set(ids)) != expected_count:
        raise ValueError("Anonim kimlikler tekrar ediyor.")
    if any(not x or Path(x).name != x or x in (".", "..") for x in ids):
        raise ValueError("Gecersiz anonim gorsel kimligi.")

    try:
        assignments.sort(key=lambda row: int(row["rating_order"]))
        order = [int(row["rating_order"]) for row in assignments]
    except (ValueError, TypeError) as e:
        raise ValueError("rating_order tam sayi olmali.") from e
    if order != list(range(1, expected_count + 1)):
        raise ValueError(f"rating_order 1-{expected_count} arasinda benzersiz olmali.")

    groups = defaultdict(list)
    for row in guide:
        groups[row["scenario_id"]].append(row)
    scenarios = set(row["scenario_id"] for row in assignments)
    expected_scenarios = EXPERIMENTS[experiment_key]["scenarios"]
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
    if len(list(images.glob("*.png"))) != expected_count:
        raise ValueError(f"Anonim images klasorunde tam {expected_count} PNG olmali.")

    return assignments, criteria, paths


@st.cache_data(show_spinner=False, max_entries=2)
def load_pack_cached(experiment_key):
    return load_pack(experiment_key)


def is_complete(answer: dict) -> bool:
    return all(answer.get(k) in (0, 1) for k in CRITERION_FIELDS) and answer.get("visual_quality") in (1, 2, 3, 4, 5)


ANSWER_FIELDS = CRITERION_FIELDS + ["visual_quality"]
TABLE = "promptlab.short_ratings_v4"
STATE = "promptlab_short_v4"


def database_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        try:
            url = st.secrets.get("DATABASE_URL")
        except (FileNotFoundError, KeyError):
            pass
    if not url:
        raise RuntimeError("DATABASE_URL is not configured")
    return url


@st.cache_resource(show_spinner=False)
def get_connection_pool():
    from psycopg_pool import ConnectionPool

    return ConnectionPool(
        conninfo=database_url(),
        kwargs={"connect_timeout": 8},
        min_size=1,
        max_size=5,
        timeout=12,
        max_idle=120,
        open=True
    )


def connect():
    return get_connection_pool().connection()


def load_responses(participant):
    from psycopg.rows import dict_row
    results = {group: {} for group in EXPERIMENTS}
    with connect() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(f"SELECT experiment, blind_id, c1, c2, c3, c4, c5, visual_quality FROM {TABLE} WHERE rater_id = %s", (participant,))
            for row in cur.fetchall():
                if row["experiment"] in results:
                    results[row["experiment"]][row["blind_id"]] = {
                        field: row[field] for field in ANSWER_FIELDS if row[field] is not None
                    }
    return results


def save_answer(participant, group, assignment, field, value):
    # Only known column names can be interpolated. All values are bound parameters.
    if group not in EXPERIMENTS or field not in ANSWER_FIELDS:
        raise ValueError("Invalid experiment or answer field")
    if type(value) is not int or value not in (range(1, 6) if field == "visual_quality" else (0, 1)):
        raise ValueError("Invalid answer value")
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(f"""
                INSERT INTO {TABLE} (rater_id, experiment, blind_id, rating_order, {field})
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (rater_id, experiment, blind_id)
                DO UPDATE SET {field} = EXCLUDED.{field}, updated_at = now()
                RETURNING c1, c2, c3, c4, c5, visual_quality
            """, (participant, group, assignment["blind_id"], int(assignment["rating_order"]), value))
            row = cur.fetchone()
    # Context manager commits before returning; never advance on failed writes.
    return {k: v for k, v in zip(ANSWER_FIELDS, row) if v is not None}


def first_unanswered(assignments, responses):
    for index, row in enumerate(assignments):
        answer = responses.get(row["blind_id"], {})
        for step, field in enumerate(ANSWER_FIELDS):
            if answer.get(field) not in (range(1, 6) if field == "visual_quality" else (0, 1)):
                return index, step
    return len(assignments) - 1, 5


def position_key(group):
    return f"{STATE}_{group}_position"


def go_to(group, index, step=0):
    st.session_state[position_key(group)] = (index, step)
    st.rerun()


def completed_count(assignments, responses):
    return sum(is_complete(responses.get(row["blind_id"], {})) for row in assignments)


def fireworks():
    parts = ['<div class="pl-fireworks" aria-hidden="true">']
    colors = ['#5279e8', '#f2a447', '#4bbfa5', '#e478a5', '#9d83df']
    for i, x in enumerate((18, 50, 82)):
        parts.append(f'<div class="pl-burst" style="--x:{x}%;--y:{42+i%2*20}%">')
        for j in range(12):
            angle = 2*math.pi*j/12
            parts.append(f'<i class="pl-spark" style="--dx:{math.cos(angle)*55:.1f}px;--dy:{math.sin(angle)*43:.1f}px;--c:{colors[j%len(colors)]};--delay:{i*.18:.2f}s"></i>')
        parts.append('</div>')
    st.markdown(''.join(parts) + '</div>', unsafe_allow_html=True)


STYLE = """
<style>
:root { --pl-ink:#23334b; --pl-muted:#607287; --pl-mint:#dff8ef; --pl-sky:#e7efff; --pl-peach:#ffeddc; --pl-outline:#dae4f0; }
[data-testid="stAppViewContainer"] {
  background:radial-gradient(ellipse at 9% 6%,#dff7f0 0,transparent 38%),
    radial-gradient(ellipse at 92% 4%,#ffe8da 0,transparent 34%),
    linear-gradient(165deg,#f9fcff 2%,#f7f6ff 100%);
  color:var(--pl-ink);
}
[data-testid="stHeader"]{background:transparent;}
.block-container{max-width:790px;padding-top:1rem;padding-bottom:3.5rem;}
#MainMenu, footer{visibility:hidden;}
.pl-hero{position:relative;isolation:isolate;overflow:hidden;border-radius:27px;padding:26px 26px 20px;margin:2px 0 18px;
  background:linear-gradient(120deg, #ffffffee,#edf8ffed 50%,#fff4eddb);
  border:1px solid #dbe6f0;box-shadow:0 14px 39px rgba(61,80,115,.09);animation:pl-enter .55s ease-out both;}
.pl-orb{position:absolute;z-index:-1;width:180px;height:180px;border-radius:50%;filter:blur(2px);opacity:.52;animation:pl-float 7s ease-in-out infinite alternate;}
.pl-orb.one{right:-66px;top:-92px;background:#b6e6f7;}
.pl-orb.two{right:78px;bottom:-150px;background:#ffdbbc;animation-delay:-3s;}
.pl-eyebrow{display:inline-block;padding:7px 12px;border-radius:30px;background:#e3f6ee;color:#196a59;font-size:.73rem;font-weight:850;letter-spacing:.095em;margin-bottom:10px;}
.pl-headline{font-size:clamp(1.7rem,3vw,2.34rem);color:#24334a;font-weight:900;letter-spacing:-.05em;line-height:1.15;margin:0 0 10px;}
.pl-desc{color:#60748a;font-size:.95rem;max-width:620px;line-height:1.55;margin:0 0 10px;}
.pl-tags{display:flex;flex-wrap:wrap;gap:8px;margin-top:13px;}
.pl-tag{display:inline-flex;padding:7px 12px;border:1px solid #dce7ed;border-radius:30px;background:#fffdfddc;font-size:.81rem;color:#3f5773;font-weight:750;}
.pl-howto{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:8px 0 16px;}
.pl-how{background:#ffffffd9;border:1px solid var(--pl-outline);border-radius:17px;padding:12px 13px;min-height:95px;}
.pl-how strong{display:block;font-size:.83rem;color:#263e58;margin:3px 0 4px;}
.pl-how span{font-size:.76rem;color:#637589;line-height:1.32;display:block;}
.pl-note{color:#617489;font-size:.85rem;margin:4px 0 11px;}
.pl-status{display:flex;flex-wrap:wrap;gap:7px;margin:12px 0;}
.pl-status span{background:#fff;border:1px solid #e0e8f1;border-radius:80px;padding:7px 12px;color:#37536d;font-weight:750;font-size:.78rem;}
.pl-status .strong{background:#e0f7ef;color:#226b55;border-color:#beebd7;}
.pl-card{background:#fffffff5;border:1px solid #dce6ef;border-radius:22px;padding:20px 20px 19px;
  box-shadow:0 12px 27px rgba(47,68,104,.07);margin:13px 0 11px;animation:pl-enter .26s ease both;}
.pl-section{display:inline-block;color:#148779;font-size:.74rem;font-weight:850;letter-spacing:.09em;margin:0 0 10px;}
.pl-question{font-size:1.27rem;font-weight:820;color:#253850;line-height:1.42;margin:0 0 9px;}
.pl-hint{font-size:.88rem;color:#65788b;line-height:1.5;}
.pl-steps{display:flex;gap:7px;align-items:center;margin:8px 0 13px;}
.pl-dot{width:26px;height:8px;border-radius:20px;background:#d7e0eb;}
.pl-dot.done{background:#82d9c6;}.pl-dot.current{background:#6f8ffa;animation:pl-pulse 1.7s ease-in-out infinite;}
.pl-finish{background:linear-gradient(128deg,#e6fbf3,#e9f0ff 66%,#fff2de);border:1px solid #d0e5e7;
 border-radius:26px;padding:26px 24px 21px;box-shadow:0 14px 35px rgba(50,80,110,.1);margin:16px 0;animation:pl-enter .6s ease both;}
.pl-finish-title{color:#203e55;font-size:1.7rem;font-weight:900;line-height:1.23;margin-bottom:10px;}
.pl-finish-sub{color:#526c7d;font-size:.96rem;line-height:1.55;}
[data-testid="stImage"]{max-width:550px;margin:0 auto 10px;}
[data-testid="stImage"] img{max-height:440px;object-fit:contain;border-radius:22px;border:4px solid #ffffff;box-shadow:0 14px 32px rgba(47,67,94,.14);}
[data-testid="stExpander"]{border-radius:17px;border-color:#e0e8f2;background:#ffffffbd;}
.stButton>button, .stDownloadButton>button{border-radius:16px;min-height:3.05rem;font-weight:750;
 border:1px solid #dbe5ef;box-shadow:0 4px 0 rgba(47,73,97,.045);transition:transform .12s ease,box-shadow .12s ease;}
.stButton>button:hover, .stDownloadButton>button:hover{transform:translateY(-2px);box-shadow:0 6px 17px rgba(42,78,124,.11);}
.stButton>button[kind="primary"],.stDownloadButton>button[kind="primary"]{
 background:linear-gradient(110deg,#4776e6,#597bd3);border-color:#5373cc;color:#fff;}
[data-testid="stProgressBar"] div[role="progressbar"]{background:linear-gradient(90deg,#6fd5b5,#7392f2);}
@keyframes pl-float{0%{transform:translate3d(0,0,0) scale(1)}100%{transform:translate3d(-17px,15px,0) scale(1.12)}}
@keyframes pl-enter{from{opacity:0;transform:translateY(12px)}to{opacity:1;transform:translateY(0)}}
@keyframes pl-pulse{0%,100%{opacity:1}50%{opacity:.5}}
@media(max-width:650px){
 .block-container{padding:.75rem .76rem 2.8rem;}.pl-hero{padding:19px 15px 16px;border-radius:20px;}
 .pl-howto{grid-template-columns:1fr;gap:7px}.pl-how{min-height:0;padding:9px 11px;}
 .pl-how strong{margin:0 0 3px}.pl-headline{font-size:1.65rem}.pl-question{font-size:1.07rem;}
 .pl-card{padding:15px 14px;border-radius:18px;}[data-testid="stImage"] img{max-height:330px;border-radius:18px;}
 .stButton>button,.stDownloadButton>button{min-height:3.0rem;font-size:.9rem;}
}
@media(prefers-reduced-motion:reduce){.pl-orb,.pl-hero,.pl-card,.pl-finish,.pl-dot.current{animation:none!important;}
 .stButton>button,.stDownloadButton>button{transition:none!important;}}
.pl-welcome{font-size:.88rem;color:#526a7f;margin:4px 0 12px;line-height:1.55;}
.pl-fireworks{position:relative;height:110px;overflow:hidden;pointer-events:none;}
.pl-burst{position:absolute;left:var(--x);top:var(--y);width:5px;height:5px;}
.pl-spark{position:absolute;width:7px;height:7px;border-radius:50%;background:var(--c);opacity:0;animation:pl-fire 1.5s ease-out var(--delay) 2 both;}
@keyframes pl-fire{0%{transform:translate(0,0) scale(.4);opacity:0;} 14%{opacity:1;} 65%{opacity:1;} 100%{transform:translate(var(--dx),var(--dy)) scale(.15);opacity:0;}}
@media(prefers-reduced-motion:reduce){.pl-fireworks{display:none;}}

.pl-fast-image {
    max-width: 550px;
    margin: 0 auto 10px;
    text-align: center;
}

.pl-fast-image img {
    display: block;
    width: 100%;
    max-height: 440px;
    object-fit: contain;
    border-radius: 22px;
    border: 4px solid #ffffff;
    box-shadow: 0 14px 32px rgba(47,67,94,.14);
}

@media(max-width:650px) {
    .pl-fast-image img {
        max-height: 330px;
        border-radius: 18px;
    }
}

</style>
"""


def app():
    st.set_page_config(page_title="PromptLab | Görsel Görevleri ✨", page_icon="🎨", layout="centered", initial_sidebar_state="collapsed")
    st.markdown(STYLE, unsafe_allow_html=True)
    st.markdown("""
    <div class="pl-hero">
      <div class="pl-orb one"></div><div class="pl-orb two"></div>
      <span class="pl-eyebrow">✨ PROMPTLAB · GÖRSEL GÖREVLERİ</span>
      <div class="pl-headline">Bir görsel, altı küçük görev 🎨</div>
      <div class="pl-desc">Bir araştırmaya katkıda bulunmak ister misin? Görselleri incele ve kendi gözlemine göre değerlendir. Bu bir sınav değil.</div>
      <div class="pl-tags"><span class="pl-tag">🖼️ 14 görsel</span><span class="pl-tag">🎯 6 soru / görsel</span><span class="pl-tag">🌿 İki bölüm</span></div>
    </div>""", unsafe_allow_html=True)

    identity_path = ROOT / "short_browser_identity"
    if not (identity_path / "index.html").is_file():
        st.error("Uygulama şu anda açılamıyor. Lütfen araştırmacıya bildir.")
        st.stop()
    identity = components.declare_component("promptlab_short_identity_v4", path=str(identity_path))
    raw = identity(key=f"{STATE}_browser", default=None)
    if raw is None:
        st.caption("Değerlendirme hazırlanıyor…")
        st.stop()
    if raw == "storage_unavailable":
        st.warning("Devam etmek için tarayıcının site verilerini saklamasına izin ver ve sayfayı yenile.")
        st.stop()
    try:
        participant = uuid.UUID(str(raw))
        if participant.version != 4:
            raise ValueError("Invalid identity")
    except (ValueError, TypeError, AttributeError):
        st.error("Oturum açılamadı. Lütfen sayfayı yenile.")
        st.stop()

    try:
        packs = {group: load_pack_cached(group) for group in EXPERIMENTS}
    except (OSError, ValueError, KeyError):
        st.error("Görseller şu anda yüklenemedi. Lütfen araştırmacıya bildir.")
        st.stop()

    data_key = f"{STATE}_data"
    if st.session_state.get(f"{STATE}_participant") != str(participant) or data_key not in st.session_state:
        try:
            st.session_state[data_key] = load_responses(participant)
        except Exception:
            st.error("Kayıt sistemine bağlanılamadı. Lütfen tekrar dene.")
            if st.button("Tekrar dene", key=f"{STATE}_retry"):
                st.rerun()
            st.stop()
        st.session_state[f"{STATE}_participant"] = str(participant)
        for group in EXPERIMENTS:
            st.session_state.pop(position_key(group), None)
        st.session_state.pop(f"{STATE}_active", None)
        st.session_state.pop(f"{STATE}_celebrated", None)
    data = st.session_state[data_key]
    counts = {g: completed_count(packs[g][0], data[g]) for g in EXPERIMENTS}
    all_done = all(counts[g] == EXPERIMENTS[g]["count"] for g in EXPERIMENTS)
    st.progress(sum(counts.values()) / 14, text=f"Genel ilerleme · {sum(counts.values())}/14 görsel")
    if all_done:
        st.markdown('<div class="pl-finish"><div class="pl-finish-title">🎉 Harikasın, tamamladın!</div><div class="pl-finish-sub">14 görselin değerlendirmesi kaydedildi. Araştırmamıza katkın için teşekkür ederiz! Artık sayfayı kapatabilirsin.</div></div>', unsafe_allow_html=True)
        if not st.session_state.get(f"{STATE}_celebrated"):
            fireworks()
            st.session_state[f"{STATE}_celebrated"] = True
        st.stop()

    st.markdown('<div class="pl-welcome">Görsele dikkatlice bak. İstenen özellik açıkça varsa <b>Var</b>, yoksa ya da belirsizse <b>Yok</b> seç. Son olarak görselin genel kalitesini puanla. Yanıtların otomatik kaydedilir; aynı tarayıcıyla kaldığın yerden devam edebilirsin.</div>', unsafe_allow_html=True)
    active_key = f"{STATE}_active"
    if active_key not in st.session_state:
        st.session_state[active_key] = next(g for g in EXPERIMENTS if counts[g] < EXPERIMENTS[g]["count"])
    group = st.session_state[active_key]
    cols = st.columns(2, gap="small")
    for col, g in zip(cols, EXPERIMENTS):
        spec = EXPERIMENTS[g]
        complete = counts[g] == spec["count"]
        label = f"{'✅' if complete else spec['theme']} {spec['label']} · {counts[g]}/{spec['count']}"
        if col.button(label, type="primary" if group == g else "secondary", width="stretch", key=f"{STATE}_select_{g}"):
            st.session_state[active_key] = g
            st.rerun()

    assignments, criteria, paths = packs[group]
    responses = data[group]
    total = len(assignments)
    if counts[group] == total:
        st.markdown('<div class="pl-finish"><div class="pl-finish-title">✨ Bölüm tamamlandı!</div><div class="pl-finish-sub">Yanıtların kaydedildi. Diğer bölüme geçerek devam edebilirsin.</div></div>', unsafe_allow_html=True)
        other = next(g for g in EXPERIMENTS if g != group)
        if st.button(f"{EXPERIMENTS[other]['theme']} {EXPERIMENTS[other]['label']} bölümüne geç →", type="primary", width="stretch", key=f"{STATE}_continue"):
            st.session_state[active_key] = other
            st.rerun()
        st.stop()

    index, step = st.session_state.get(position_key(group), first_unanswered(assignments, responses))
    selected = assignments[index]
    bid, scenario = selected["blind_id"], selected["scenario_id"]
    answer = responses.get(bid, {})
    st.markdown(f'<div class="pl-status"><span class="strong">🖼️ Görsel {index+1}/{total}</span><span>✅ {counts[group]}/{total} tamamlandı</span></div>', unsafe_allow_html=True)
    static_dir = ROOT / "static" / "short_v42" / group
    webp = static_dir / f"{bid}.webp"
    png = static_dir / f"{bid}.png"

    asset = webp if webp.is_file() else png

    if asset.is_file():
        url = f"app/static/short_v42/{group}/{asset.name}"
        st.markdown(
            f'<div class="pl-fast-image">'
            f'<img src="{html.escape(url, quote=True)}" '
            f'alt="Degerlendirme gorseli">'
            f'</div>',
            unsafe_allow_html=True
        )
    else:
        st.image(str(paths[bid]), width="stretch")
    st.markdown('<div class="pl-steps">' + ''.join(f'<span class="pl-dot {"done" if i < step else "current" if i == step else ""}"></span>' for i in range(6)) + '</div>', unsafe_allow_html=True)

    def advance():
        if step < 5:
            go_to(group, index, step+1)
        # Prefer any missing answer, including earlier partial images.
        go_to(group, *first_unanswered(assignments, responses))

    def vote(field, value):
        try:
            committed = save_answer(participant, group, selected, field, value)
        except Exception:
            st.error("Yanıtın kaydedilemedi. Lütfen aynı seçeneğe tekrar bas.")
            return
        responses[bid] = committed
        advance()

    if step < 5:
        field = CRITERION_FIELDS[step]
        st.markdown(f'<div class="pl-card"><span class="pl-section">SORU {step+1}/6 · GÖRSELDE VAR MI?</span><div class="pl-question">{html.escape(criteria[scenario][step])}</div><div class="pl-hint">Açıkça varsa <b>Var</b>; yoksa, belirsizse veya ayrıntı yanlışsa <b>Yok</b> seç.</div></div>', unsafe_allow_html=True)
        cols = st.columns(2, gap="medium")
        for col, value, label in zip(cols, (1, 0), ("✓ Var", "✗ Yok")):
            if col.button(label, width="stretch", type="primary" if answer.get(field) == value else "secondary", key=f"{STATE}_{group}_{bid}_{step}_{value}"):
                vote(field, value)
    else:
        field = "visual_quality"
        st.markdown('<div class="pl-card"><span class="pl-section">SORU 6/6 · GENEL KALİTE</span><div class="pl-question">Görselin genel kalitesi nasıl?</div><div class="pl-hint">1 = Çok düşük · 2 = Düşük · 3 = Orta · 4 = İyi · 5 = Çok iyi.</div></div>', unsafe_allow_html=True)
        for rating, col in enumerate(st.columns(5, gap="small"), 1):
            if col.button(f"⭐{rating}", width="stretch", type="primary" if answer.get(field) == rating else "secondary", key=f"{STATE}_{group}_{bid}_quality_{rating}"):
                vote(field, rating)

    back, forward = st.columns(2, gap="medium")
    if back.button("← Önceki soru", disabled=(index == 0 and step == 0), width="stretch", key=f"{STATE}_back_{group}_{index}_{step}"):
        go_to(group, index, step-1) if step else go_to(group, index-1, 5)
    valid = answer.get(field) in (range(1, 6) if step == 5 else (0, 1))
    if forward.button("Sonraki soru →" if step < 5 else "Sonraki görsel →", disabled=not valid, width="stretch", key=f"{STATE}_next_{group}_{index}_{step}"):
        advance()


def cli_check() -> None:
    print('=== PROMPTLAB KISA DEGERLENDIRME V4 KONTROLU ===')
    total=0
    for group, spec in EXPERIMENTS.items():
        assignments, criteria, paths = load_pack(group)
        for row in assignments:
            with paths[row['blind_id']].open('rb') as image_file:
                if image_file.read(8) != b'\x89PNG\r\n\x1a\n':
                    raise ValueError(f"PNG imzasi gecersiz: {row['blind_id']}")
        total+=len(assignments)
        print(f"{group}: {len(assignments)} anonim PNG, {len(criteria)} senaryo - OK")
    if total!=14:
        raise ValueError(f'14 anonim PNG bekleniyor; bulundu: {total}')
    print('BASARILI: 14 anonim PNG, 6 soru/gorsel, ozet ekrani yok; API kullanilmadi.')


if __name__ == '__main__':
    import sys
    if len(sys.argv)==2 and sys.argv[1]=='--check':
        try:
            cli_check()
        except (OSError,ValueError,KeyError) as exc:
            print(f'HATA: {exc}')
            raise SystemExit(1) from exc
    elif len(sys.argv)==1:
        app()
    else:
        raise SystemExit('Kullanim: python promptlab_evaluation_short_v4.py --check'
                         '\nveya python -m streamlit run promptlab_evaluation_short_v4.py')

