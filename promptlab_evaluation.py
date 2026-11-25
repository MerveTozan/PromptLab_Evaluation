from __future__ import annotations

import csv
import html
import io
from collections import defaultdict
from pathlib import Path

import streamlit as st
import psycopg
from psycopg.types.json import Jsonb
import secrets
import hashlib
import hmac
import re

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


def read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader.fieldnames or []), list(reader)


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
            "notes": answer.get("notes", ""),
        }
        for key in CRITERION_FIELDS + ["visual_quality"]:
            row[key] = answer.get(key, "")
        writer.writerow(row)
    return out.getvalue().encode("utf-8-sig")


def db():
    return psycopg.connect(st.secrets['DATABASE_URL'], connect_timeout=10)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_participant(group):
    token = secrets.token_urlsafe(32)
    rid = 'P-' + secrets.token_hex(8)
    with db() as conn:
        conn.execute('INSERT INTO promptlab.participants (token_hash, experiment, rater_id) VALUES (%s,%s,%s)', (digest(token), group, rid))
    return token


def read_participant(token, group):
    with db() as conn:
        row = conn.execute('SELECT rater_id, answers, submitted FROM promptlab.participants WHERE token_hash=%s AND experiment=%s', (digest(token),group)).fetchone()
    return row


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
        st.rerun()
    for group in EXPERIMENTS:
        assignments, _, _ = load_pack(group)
        with db() as conn:
            rows = conn.execute('SELECT rater_id, answers, submitted FROM promptlab.participants WHERE experiment=%s ORDER BY rater_id',(group,)).fetchall()
        finished = [r for r in rows if r[2]]
        st.subheader(EXPERIMENTS[group]['label'])
        st.write(f'Başlayan: {len(rows)} | Gönderen: {len(finished)}')
        out = io.StringIO(newline='')
        writer = csv.DictWriter(out, fieldnames=RATING_FIELDS)
        writer.writeheader()
        for rid, answers, _ in finished:
            data = export_ratings(assignments, answers, rid).decode('utf-8-sig')
            writer.writerows(csv.DictReader(io.StringIO(data)))
        st.download_button('Tamamlanan oyları indir', out.getvalue().encode('utf-8-sig'), file_name=f'ratings_online_{group}.csv', mime='text/csv', key=group)


def app():
    st.set_page_config(page_title='PromptLab | Görsel Değerlendirme', page_icon='🖼️', layout='centered')
    st.title('PromptLab')
    st.caption('Anonim görsel değerlendirme')
    if st.query_params.get('admin') == '1':
        admin()
        return
    group = st.query_params.get('experiment', 'base')
    if group not in EXPERIMENTS:
        st.error('Geçersiz deney bağlantısı.'); return
    assignments, criteria, paths = load_pack(group)
    st.subheader(EXPERIMENTS[group]['label'])
    token = st.query_params.get('resume', '')
    if not token:
        st.write('12 görseli, her biri için 5 kriter ve 1 kalite puanı ile değerlendireceksiniz. Katılım gönüllüdür. İsim veya telefon numarası istemiyoruz. Puanlar akademik araştırma için saklanacaktır.')
        st.caption('Katılmak istemiyorsanız sayfayı kapatabilirsiniz. Her deney için yalnızca bir kez katılınız.')
        if st.button('Gönüllü olarak katılıyorum', type='primary', width='stretch'):
            st.query_params['experiment'] = group
            st.query_params['resume'] = create_participant(group)
            st.rerun()
        return
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        st.error('Geçersiz devam bağlantısı.'); return
    participant = read_participant(token, group)
    if not participant:
        st.error('Oturum bulunamadı.'); return
    rid, responses, submitted = participant
    if submitted:
        st.success('Değerlendirmeniz kaydedildi. Katılımınız için teşekkür ederiz!')
        return
    st.caption('Devam etmek için bu kişisel sayfa adresini saklayabilirsiniz. Başkalarıyla paylaşmayın.')
    done = sum(is_complete(responses.get(a['blind_id'], {})) for a in assignments)
    st.progress(done/12, text=f'{done}/12 görsel tamamlandı')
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
            st.rerun()
        if st.button('Son görseli düzenle', width='stretch'):
            st.session_state[index_key] = 11; st.rerun()
        return
    item = assignments[index]
    bid = item['blind_id']
    answer = responses.get(bid,{})
    st.write(f'**Görsel {index+1}/12**')
    st.image(str(paths[bid]), width='stretch')
    with st.form(f'vote_{rid}_{bid}'):
        values = {}
        for i, question in enumerate(criteria[item['scenario_id']],1):
            field = f'c{i}'
            values[field] = st.radio(question, [1,0], index=([1,0].index(answer[field]) if answer.get(field) in (0,1) else None), format_func=lambda x: 'Var' if x==1 else 'Yok', horizontal=True, key=f'{rid}_{bid}_{field}')
        quality = answer.get('visual_quality')
        values['visual_quality'] = st.radio('Görselin genel kalitesi', [1,2,3,4,5], index=quality-1 if quality in range(1,6) else None, horizontal=True, key=f'{rid}_{bid}_quality')
        st.caption('1: Çok düşük · 5: Çok iyi')
        values['notes'] = st.text_area('Not (isteğe bağlı; kişisel bilgi yazmayınız)', value=answer.get('notes',''), max_chars=500)
        if st.form_submit_button('Kaydet ve devam et', type='primary', width='stretch'):
            if not is_complete(values):
                st.warning('Lütfen tüm soruları yanıtlayın.')
            else:
                save(token, group, bid, values)
                st.session_state[index_key] = index+1
                st.rerun()
    if st.button('← Önceki görsel', disabled=index==0, width='stretch'):
        st.session_state[index_key] = index-1; st.rerun()


if __name__ == '__main__':
    try:
        app()
    except Exception:
        st.error('İşlem tamamlanamadı. Bağlantınızı kontrol edip tekrar deneyiniz. Sorun devam ederse araştırma ekibine bildiriniz.')
