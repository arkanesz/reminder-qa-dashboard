import html
import re
import urllib.parse
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone

import altair as alt
import pandas as pd
import streamlit as st

import common
import check_done_qa
import check_stale_tickets
import generate_report
import lavender_auth
import send_reminder
import supabase_backend as backend

SESSION_PARAM = "s"
SESSION_MAX_AGE = 7 * 24 * 3600  # 7 hari (informational; token itself does not expire server-side)
JAKARTA_TZ = timezone(timedelta(hours=7))

st.set_page_config(page_title="QA Dashboard", layout="wide")
backend.init_db()


@st.cache_data(ttl=120, show_spinner=False)
def cached_query(query, params=None):
    return common.run_query(query, params)


@st.cache_data(ttl=300, show_spinner=False)
def cached_phone_map():
    rows = common.run_query("SELECT name, phone FROM users WHERE phone IS NOT NULL")
    return {name: phone for name, phone in rows if phone}


@st.cache_data(ttl=1800, show_spinner=False)
def cached_signed_url(storage_path):
    return backend.get_signed_url(storage_path)


@st.cache_data(ttl=300, show_spinner=False)
def cached_reporter_phones():
    return backend.get_all_reporter_phones()


@st.cache_data(ttl=60, show_spinner=False)
def cached_history_codes():
    return backend.get_issue_codes_with_followups()


@st.cache_data(ttl=30, show_spinner=False)
def cached_followups_batch(issue_codes):
    return backend.get_followups_batch(issue_codes)


@st.cache_data(ttl=1800, show_spinner=False)
def cached_signed_urls_batch(storage_paths):
    return backend.get_signed_urls_batch(storage_paths)


@st.cache_data(ttl=30, show_spinner=False)
def cached_wa_log_batch(issue_codes):
    return backend.get_wa_log_batch(issue_codes)


@st.cache_data(ttl=3600, show_spinner=False)
def cached_bot_info():
    try:
        return common.get_telegram_bot_info()
    except Exception:
        return None


def telegram_bot_caption():
    bot_info = cached_bot_info()
    if bot_info and bot_info.get("username"):
        st.caption(f"📤 Bot Telegram: @{bot_info['username']}")


TICKET_LOOKUP_QUERY = """
SELECT
  p.key || '-' || i.key_num AS issue_code,
  i.title,
  wfstat.name AS status,
  'https://tulip.prestisa.id/projects/' || p.id || '/issue/' || p.key || '-' || i.key_num AS issue_link
FROM issues i
LEFT JOIN projects p ON i.project_id = p.id
LEFT JOIN workflow_statuses wfstat ON wfstat.id = i.status_id
WHERE (p.key || '-' || i.key_num) = ANY(%(codes)s)
"""

SUMMARY_QUERY = """
SELECT
  (
    SELECT NULLIF(COUNT(sub.id), 0)
    FROM issues sub
    WHERE sub.parent_issue_id = i.id
  ) AS total_subtasks,
  us1.name AS reporter,
  wfstat.name AS status,
  CASE
    WHEN EXISTS (
      SELECT 1 FROM issues sub WHERE sub.parent_issue_id = i.id AND sub.deleted_at IS NULL
    )
    THEN (
      SELECT COALESCE(SUM(sub.story_points), 0) FROM issues sub
      WHERE sub.parent_issue_id = i.id AND sub.deleted_at IS NULL
    )
    ELSE COALESCE(i.story_points, 0)
  END AS story_hour
FROM issues i
LEFT JOIN issues parent ON parent.id = i.parent_issue_id
LEFT JOIN projects p ON i.project_id = p.id
LEFT JOIN users us1 ON us1.id = i.reporter_id
LEFT JOIN workflow_statuses wfstat ON wfstat.id = i.status_id
LEFT JOIN issue_types itp ON itp.id = i.type_id
WHERE
  wfstat.name IN %(statuses)s
  AND (itp.name != 'Sub-task' OR itp.name IS NULL)
  AND p.key || '-' || parent.key_num IS NULL
"""

WEEKLY_FLOW_QUERY = """
SELECT
  p.key || '-' || i.key_num AS issue_code,
  us1.name AS reporter,
  'https://tulip.prestisa.id/projects/' || p.id || '/issue/' || p.key || '-' || i.key_num AS issue_link,
  wn.name AS to_status,
  ia.created_at,
  wcur.name AS current_status,
  (
    SELECT MAX(ia2.created_at) FROM issue_activities ia2
    WHERE ia2.issue_id = i.id AND ia2.field_name = 'status_id'
  ) AS last_status_change,
  (
    SELECT COUNT(*) FROM issues s
    WHERE s.parent_issue_id = i.id AND s.deleted_at IS NULL
  ) AS subtask_count,
  (
    SELECT COALESCE(SUM(s.story_points), 0) FROM issues s
    WHERE s.parent_issue_id = i.id AND s.deleted_at IS NULL
  ) AS subtask_points,
  i.story_points AS parent_points
FROM issue_activities ia
JOIN issues i ON i.id = ia.issue_id
LEFT JOIN projects p ON i.project_id = p.id
LEFT JOIN users us1 ON us1.id = i.reporter_id
LEFT JOIN issue_types itp ON itp.id = i.type_id
LEFT JOIN workflow_statuses wn ON wn.id = (ia.new_value #>> '{}')
LEFT JOIN workflow_statuses wcur ON wcur.id = i.status_id
WHERE ia.field_name = 'status_id'
  AND wn.name IN ('Ready For QA', 'Done QA', 'Revision', 'Pending QA')
  AND ia.created_at >= %(start)s
  AND ia.created_at < %(end)s
  AND i.parent_issue_id IS NULL
  AND (itp.name != 'Sub-task' OR itp.name IS NULL)
  AND i.deleted_at IS NULL
ORDER BY ia.created_at
"""

HARI_ID = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]

# A status name can carry a different color per workflow; take the one most tickets use.
STATUS_COLOR_QUERY = """
SELECT DISTINCT ON (ws.name) ws.name, ws.color
FROM workflow_statuses ws
LEFT JOIN issues i ON i.status_id = ws.id AND i.deleted_at IS NULL
WHERE ws.deleted_at IS NULL AND ws.color IS NOT NULL
GROUP BY ws.name, ws.color
ORDER BY ws.name, count(i.id) DESC
"""

HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
# Status names go into CSS selectors; skip any that could break out of one.
SAFE_STATUS_RE = re.compile(r"^[\w .()/&-]+$")


@st.cache_data(ttl=3600, show_spinner=False)
def cached_status_colors():
    rows = common.run_query(STATUS_COLOR_QUERY)
    return {
        name: color
        for name, color in rows
        if HEX_COLOR_RE.match(color or "") and SAFE_STATUS_RE.match(name or "")
    }


def status_colors():
    try:
        return cached_status_colors()
    except Exception:
        return {}  # Colors are cosmetic; never block a page on them.


def status_slug(status):
    return re.sub(r"[^a-z0-9]+", "_", (status or "").lower()).strip("_")


def status_box_key(status):
    return "status_box_" + status_slug(status)


def status_expander_key(status, ident):
    # "__" can't occur inside a slug, so "stx_done__" never matches "stx_done_qa__".
    return f"stx_{status_slug(status)}__{re.sub(r'[^A-Za-z0-9]+', '_', ident)}"


def readable_text_color(hex_color):
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
    return "#1f2937" if (0.299 * r + 0.587 * g + 0.114 * b) > 160 else "#ffffff"


def status_badge(status):
    color = status_colors().get(status)
    label = html.escape(status or "-")
    if not color:
        return f"<code>{label}</code>"
    return (
        f'<span style="background:{color};color:{readable_text_color(color)};'
        f"padding:1px 8px;border-radius:10px;font-size:0.85em;white-space:nowrap\">{label}</span>"
    )


def inject_status_styles():
    rules = []
    for status, color in status_colors().items():
        slug = status_slug(status)
        fg = readable_text_color(color)
        rules.append(
            f".st-key-status_box_{slug} {{ border-left: 6px solid {color} !important;"
            f" background: color-mix(in srgb, {color} 12%, transparent); }}"
        )
        rules.append(
            f'[class*="st-key-stx_{slug}__"] details {{ border-left: 5px solid {color} !important; }}'
        )
        rules.append(
            f'[data-testid="stMultiSelect"] span[data-tag][aria-label="{status}"],'
            f' [data-testid="stMultiSelect"] span[data-tag][aria-label="{status}"] button'
            f" {{ background-color: {color} !important; color: {fg} !important; }}"
        )
    if rules:
        # In the sidebar so the empty style element adds no gap to the page itself.
        st.sidebar.markdown(f"<style>{' '.join(rules)}</style>", unsafe_allow_html=True)


def clear_proof_state():
    for key in list(st.session_state.keys()):
        if key.startswith("proofs_state_"):
            del st.session_state[key]


def multiselect_with_reset(label, options, key, default=None):
    if key not in st.session_state:
        st.session_state[key] = list(default) if default is not None else list(options)
    else:
        st.session_state[key] = [v for v in st.session_state[key] if v in options]
    return st.multiselect(label, options, key=key)


def followed_up_today(followups, wa_logs):
    today_wib = datetime.now(JAKARTA_TZ).date()
    for row in list(followups) + list(wa_logs):
        ts = row[-1]
        if ts.astimezone(JAKARTA_TZ).date() == today_wib:
            return True
    return False


def format_wa_number(raw):
    if not raw:
        return ""
    digits = re.sub(r"\D", "", raw)
    if digits.startswith("0"):
        digits = "62" + digits[1:]
    elif not digits.startswith("62"):
        digits = "62" + digits
    return digits


def build_wa_message(issue_code, title, status, days, hours, minutes, issue_link):
    return (
        f"Halo, mau follow up tiket [{issue_code}] {title}.\n"
        f"Status saat ini: {status}, sudah H+{days} hari {hours} jam {minutes} menit "
        f"belum ada perubahan status.\n"
        f"Link tiket: {issue_link}\n"
        f"Mohon dibantu segera di-cek dan di-update progressnya ya.\n"
        f"Jika ada kendala karena tidak bisa testing (contoh: meeting atau halangan lainnya), "
        f"tolong kabari. Jika tidak ada kabar hingga jam kerja berakhir, "
        f"maka akan dieskalasi ke management. Terima kasih!"
    )


def build_bulk_wa_message(reporter, tickets):
    lines = [
        f"Halo {reporter}, mau follow up {len(tickets)} tiket berikut yang statusnya "
        f"belum ada perubahan:",
        "",
    ]
    for n, (issue_code, title, status, issue_link, days, hours, minutes) in enumerate(tickets, 1):
        lines.append(f"{n}. [{issue_code}] {title}")
        lines.append(f"   Status: {status}, sudah H+{days} hari {hours} jam {minutes} menit")
        lines.append(f"   Link: {issue_link}")
    lines += [
        "",
        "Mohon dibantu segera di-cek dan di-update progressnya ya.",
        "Jika ada kendala karena tidak bisa testing (contoh: meeting atau halangan lainnya), "
        "tolong kabari. Jika tidak ada kabar hingga jam kerja berakhir, maka akan "
        "dieskalasi ke management. Terima kasih!",
    ]
    return "\n".join(lines)


def render_bulk_wa(reporter, tickets, current_user_email, phone_map, saved_phone_map):
    by_code = {t[0]: t for t in tickets}
    with st.expander(f"📨 Kirim follow-up gabungan ke {reporter} ({len(tickets)} tiket)"):
        selected = st.multiselect(
            "Tiket yang dimasukkan ke pesan",
            list(by_code),
            default=list(by_code),
            format_func=lambda code: f"{code} — {by_code[code][1][:60]}",
            key=f"bulk_sel_{reporter}",
        )
        if not selected:
            st.caption("Pilih minimal 1 tiket.")
            return

        phone_state_key = f"saved_phone_{reporter}"
        if phone_state_key not in st.session_state:
            st.session_state[phone_state_key] = saved_phone_map.get(reporter)
        saved_phone = st.session_state[phone_state_key]

        wa_number = st.text_input(
            "Nomor WhatsApp reporter",
            value=format_wa_number(saved_phone or phone_map.get(reporter, "")),
            key=f"bulk_wa_num_{reporter}",
        )
        chosen = [by_code[c] for c in selected]
        # Key includes the selection so the drafted message follows ticket changes.
        wa_message = st.text_area(
            "Pesan",
            value=build_bulk_wa_message(reporter, chosen),
            key=f"bulk_wa_msg_{reporter}_{'-'.join(selected)}",
            height=260,
        )
        if not wa_number:
            st.caption("Isi nomor WA dulu untuk mengaktifkan tombol kirim.")
            return

        formatted_number = format_wa_number(wa_number)
        if formatted_number and formatted_number != saved_phone:
            backend.save_reporter_phone(reporter, formatted_number)
            cached_reporter_phones.clear()
            st.session_state[phone_state_key] = formatted_number

        col_send, col_mark = st.columns(2)
        with col_send:
            st.link_button(
                f"Kirim WA ke Reporter ({len(selected)} tiket)",
                f"https://wa.me/{formatted_number}?text={urllib.parse.quote(wa_message)}",
            )
        with col_mark:
            if st.button(
                f"✅ Tandai sudah dikirim ({len(selected)} tiket)",
                key=f"bulk_mark_sent_{reporter}",
            ):
                for code in selected:
                    new_id, sent_at = backend.log_wa_sent(
                        code, reporter, formatted_number, wa_message, current_user_email
                    )
                    state_key = f"wa_log_state_{code}"
                    if state_key in st.session_state and new_id not in {
                        w[0] for w in st.session_state[state_key]
                    }:
                        st.session_state[state_key].append(
                            (new_id, reporter, formatted_number, wa_message, current_user_email, sent_at)
                        )
                cached_wa_log_batch.clear()
                st.toast(f"Dicatat di riwayat kirim WA untuk {len(selected)} tiket.", icon="✅")
                st.rerun()


@st.fragment
def render_followup_section(
    issue_code,
    current_user_email,
    initial_proofs=(),
    initial_signed_urls=None,
    initial_wa_log=(),
    wa_context=None,
    phone_map=None,
    saved_phone_map=None,
    base_label=None,
):
    initial_signed_urls = initial_signed_urls or {}
    state_key = f"proofs_state_{issue_code}"
    if state_key not in st.session_state:
        st.session_state[state_key] = list(initial_proofs)
    proofs = st.session_state[state_key]

    wa_log_state_key = f"wa_log_state_{issue_code}"
    if wa_log_state_key not in st.session_state:
        st.session_state[wa_log_state_key] = list(initial_wa_log)
    wa_log = st.session_state[wa_log_state_key]

    def body():
        if base_label is not None and wa_context and wa_context.get("issue_link"):
            st.markdown(f"[Buka tiket]({wa_context['issue_link']})")

        if proofs:
            st.caption("Bukti follow-up sebelumnya:")
            for pid, storage_path, wa_number, note, uploaded_by, created_at in proofs:
                cols = st.columns([1, 3, 1])
                with cols[0]:
                    if storage_path:
                        try:
                            signed_url = initial_signed_urls.get(
                                storage_path
                            ) or cached_signed_url(storage_path)
                            st.image(signed_url, width=160)
                        except Exception:
                            st.caption("(gagal muat gambar)")
                with cols[1]:
                    st.write(f"Oleh: {uploaded_by}")
                    waktu_wib = created_at.astimezone(JAKARTA_TZ)
                    st.write(f"Waktu: {waktu_wib.strftime('%Y-%m-%d %H:%M:%S')} WIB")
                    if wa_number:
                        st.write(f"Nomor WA: {wa_number}")
                    if note:
                        st.write(f"Alasan: {note}")
                with cols[2]:
                    if st.button("🗑️ Hapus", key=f"delete_proof_{pid}"):
                        backend.delete_followup(pid, storage_path)
                        st.session_state[state_key] = [
                            p for p in st.session_state[state_key] if p[0] != pid
                        ]
                        cached_followups_batch.clear()
                        st.toast("Bukti follow-up dihapus.", icon="✅")
                        st.rerun(scope="fragment")

        uploaded_file = st.file_uploader(
            "Upload screenshot bukti follow-up WA",
            type=["png", "jpg", "jpeg"],
            key=f"upload_{issue_code}",
        )
        note_input = st.text_area(
            "Alasan mangkrak/warning dari reporter (opsional)",
            key=f"note_{issue_code}",
            height=68,
        )
        if uploaded_file is not None:
            if st.button("Simpan Screenshot", key=f"save_{issue_code}"):
                storage_path = backend.upload_screenshot(
                    issue_code,
                    uploaded_file.name,
                    uploaded_file.getbuffer(),
                    uploaded_file.type,
                )
                backend.add_followup(
                    issue_code, storage_path, "", note_input.strip(), current_user_email
                )
                st.session_state[state_key] = backend.get_followups(issue_code)
                cached_followups_batch.clear()
                st.toast("Screenshot bukti follow-up tersimpan.", icon="✅")
                st.rerun(scope="fragment")

        if wa_log:
            st.caption("Riwayat kirim WA ke reporter:")
            for log_id, reporter_log, phone_log, message_log, sent_by, sent_at in wa_log:
                sent_at_wib = sent_at.astimezone(JAKARTA_TZ)
                log_col1, log_col2 = st.columns([5, 1])
                with log_col1:
                    st.write(
                        f"- {sent_at_wib.strftime('%Y-%m-%d %H:%M:%S')} WIB — "
                        f"{sent_by} kirim ke {reporter_log} ({phone_log})"
                    )
                with log_col2:
                    if st.button("🗑️", key=f"delete_walog_{log_id}"):
                        backend.delete_wa_log(log_id)
                        st.session_state[wa_log_state_key] = [
                            w for w in st.session_state[wa_log_state_key] if w[0] != log_id
                        ]
                        cached_wa_log_batch.clear()
                        st.toast("Riwayat kirim WA dihapus.", icon="✅")
                        st.rerun(scope="fragment")

        if not wa_context:
            return

        reporter = wa_context["reporter"]
        title = wa_context["title"]
        status = wa_context["status"]
        issue_link = wa_context["issue_link"]
        days, hours, minutes = wa_context["days"], wa_context["hours"], wa_context["minutes"]
        phone_map_local = phone_map or {}
        saved_phone_map_local = saved_phone_map or {}

        st.markdown("---")
        st.caption("Kirim pesan follow-up ke WhatsApp reporter")

        phone_state_key = f"saved_phone_{reporter}"
        if phone_state_key not in st.session_state:
            st.session_state[phone_state_key] = saved_phone_map_local.get(reporter)
        saved_phone = st.session_state[phone_state_key]

        default_phone = format_wa_number(saved_phone or phone_map_local.get(reporter, ""))
        wa_number = st.text_input(
            "Nomor WhatsApp reporter",
            value=default_phone,
            key=f"wa_num_{issue_code}",
        )
        wa_message = st.text_area(
            "Pesan",
            value=build_wa_message(issue_code, title, status, days, hours, minutes, issue_link),
            key=f"wa_msg_{issue_code}",
            height=120,
        )
        if wa_number:
            formatted_number = format_wa_number(wa_number)
            if formatted_number and formatted_number != saved_phone:
                backend.save_reporter_phone(reporter, formatted_number)
                cached_reporter_phones.clear()
                st.session_state[phone_state_key] = formatted_number
                saved_phone = formatted_number
            wa_link = (
                f"https://wa.me/{formatted_number}?text={urllib.parse.quote(wa_message)}"
            )
            col_send, col_mark = st.columns(2)
            with col_send:
                st.link_button("Kirim WA ke Reporter", wa_link)
            with col_mark:
                if st.button("✅ Tandai sudah dikirim", key=f"mark_sent_{issue_code}"):
                    new_id, sent_at = backend.log_wa_sent(
                        issue_code, reporter, formatted_number, wa_message, current_user_email
                    )
                    existing_ids = {w[0] for w in st.session_state[wa_log_state_key]}
                    if new_id not in existing_ids:
                        st.session_state[wa_log_state_key].append(
                            (new_id, reporter, formatted_number, wa_message, current_user_email, sent_at)
                        )
                    cached_wa_log_batch.clear()
                    st.toast("Dicatat di riwayat kirim WA.", icon="✅")
                    st.rerun(scope="fragment")
        else:
            st.caption("Isi nomor WA dulu untuk mengaktifkan tombol kirim.")

        if saved_phone:
            st.caption(f"📌 Nomor tersimpan untuk {reporter}: {saved_phone}")

    if base_label is not None:
        label = base_label
        if followed_up_today(proofs, wa_log):
            label = f":green[✅ Sudah follow-up hari ini] — {label}"
        status = (wa_context or {}).get("status")
        with st.expander(label, key=status_expander_key(status, issue_code) if status else None):
            body()
    else:
        body()


def show_lavender_connection_error(exc):
    st.error(f"Gagal konek ke database Lavender: {exc}")
    ip = lavender_auth.get_public_ip()
    if ip:
        st.warning(
            f"Kemungkinan IP ini belum di-whitelist di Lavender: **{ip}**\n\n"
            "Tolong tambahkan IP ini ke whitelist Lavender, lalu coba lagi."
        )
    else:
        st.warning("Gagal juga mendeteksi IP publik saat ini. Coba lagi beberapa saat.")


def login_form():
    col_left, col_mid, col_right = st.columns([1, 1.2, 1])
    with col_mid:
        st.markdown(
            "<h1 style='text-align: center;'>Scrum Master Dashboard Monitoring</h1>",
            unsafe_allow_html=True,
        )
        with st.form("login_form"):
            email = st.text_input("Email")
            password = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Login")

    if not submitted:
        return

    with st.spinner("Memverifikasi akun..."):
        try:
            user = lavender_auth.find_user(email.strip())
        except Exception as e:
            show_lavender_connection_error(e)
            return

        if not user:
            st.error("Email tidak ditemukan di Lavender.")
            return

        _, name, user_email, hashed = user
        if not lavender_auth.verify_password(password, hashed):
            st.error("Password salah.")
            return

        if not (lavender_auth.is_admin(user_email) or backend.is_activated(user_email)):
            st.warning(
                "Login berhasil, tapi akun Anda belum diaktivasi untuk dashboard ini. "
                "Hubungi Faris untuk aktivasi akses."
            )
            return

        token = backend.create_session(user_email, name)

    st.query_params[SESSION_PARAM] = token
    st.session_state.user = {
        "email": user_email,
        "name": name,
        "is_admin": lavender_auth.is_admin(user_email),
    }
    st.rerun()


def page_reminder():
    st.header("Reminder QA")
    st.caption(
        "Daftar tiket yang menunggu testing (Ready For QA, In QA, Pending QA, Checking), "
        "dikelompokkan per reporter beserta link tiketnya. Tombol \"Kirim ke Telegram\" "
        "memformat pesan ini untuk di-share ke grup management."
    )
    with st.spinner("Memuat data tiket..."):
        rows = cached_query(send_reminder.QUERY)
    grouped = send_reminder.group_tickets(rows) if rows else {}

    col1, col2 = st.columns(2)
    with col1:
        if st.button("🔄 Refresh data", key="refresh_reminder"):
            cached_query.clear()
            st.rerun()
    with col2:
        if rows and st.button("Kirim ke Telegram", key="btn_send_reminder"):
            message = send_reminder.build_message(grouped)
            common.send_telegram(message)
            st.success(f"Terkirim ke Telegram ({len(rows)} tiket, {len(grouped)} reporter).")
        telegram_bot_caption()

    if not rows:
        st.info("Tidak ada tiket Ready For QA / In QA / Pending QA / Checking saat ini.")
        return

    for reporter, statuses in grouped.items():
        with st.expander(f"{reporter}", expanded=True):
            for status in send_reminder.STATUS_ORDER:
                links = statuses.get(status)
                if not links:
                    continue
                st.markdown(status_badge(status), unsafe_allow_html=True)
                for project_key, key_num, issue_link in links:
                    st.markdown(f"- [{project_key}-{key_num}]({issue_link})")


def page_report():
    st.header("Report Rekap")
    st.caption(
        "Rekap jumlah tiket utama dan subtask per reporter. Tombol \"Kirim ke Telegram\" "
        "memformat pesan ini sebagai laporan untuk dikirim ke atasan."
    )

    selected_statuses = multiselect_with_reset(
        "Filter status",
        generate_report.ALL_STATUS_OPTIONS,
        key="report_statuses",
        default=generate_report.DEFAULT_STATUSES,
    )
    if not selected_statuses:
        st.warning("Pilih minimal 1 status.")
        return

    with st.spinner("Memuat data tiket..."):
        rows = cached_query(generate_report.QUERY, {"statuses": tuple(selected_statuses)})
    grouped = generate_report.group_tickets(rows) if rows else {}

    col1, col2 = st.columns(2)
    with col1:
        if st.button("🔄 Refresh data", key="refresh_report"):
            cached_query.clear()
            st.rerun()
    with col2:
        if rows and st.button("Kirim ke Telegram", key="btn_send_report"):
            message = generate_report.build_message(grouped)
            common.send_telegram(message)
            total = sum(len(v) for v in grouped.values())
            st.success(f"Terkirim ke Telegram ({total} tiket, {len(grouped)} reporter).")
        telegram_bot_caption()

    if not rows:
        st.info("Tidak ada tiket untuk direkap.")
        return

    for reporter, tickets in grouped.items():
        subtask_sum = sum(t[2] for t in tickets if t[2])
        main_ticket_count = sum(1 for t in tickets if not t[2])
        parts = []
        if subtask_sum > 0:
            parts.append(f"{subtask_sum} Subtask")
        if main_ticket_count > 0:
            parts.append(f"{main_ticket_count} Tiket Utama")
        if not parts:
            parts = ["0 Subtask"]

        with st.expander(f"{reporter} (Total: {', '.join(parts)})", expanded=True):
            for issue_code, title, total_subtasks, status in tickets:
                label = f"{total_subtasks} Subtask" if total_subtasks else "1 Tiket Utama"
                st.markdown(
                    f"- [{html.escape(issue_code)}] {html.escape(title or '')} ({label}) "
                    f"{status_badge(status)}",
                    unsafe_allow_html=True,
                )


DASHBOARD_STATUS_OPTIONS = ["Ready For QA", "In QA", "Pending QA", "Code Review", "Checking", "Done QA"]


def page_done_qa():
    st.header("Done QA - Cek Komentar Reporter")
    st.caption(
        "Tiket dengan status Done QA. Syarat siap rilis: status sudah Done QA DAN "
        "reporter sudah komen di tiketnya setelah status berubah. Tombol \"Kirim ke "
        "Telegram\" memformat pesan ini untuk di-share."
    )

    with st.spinner("Memuat data tiket..."):
        rows = cached_query(check_done_qa.QUERY, check_done_qa.QUERY_PARAMS)

    col1, col2 = st.columns(2)
    with col1:
        if st.button("🔄 Refresh data", key="refresh_done_qa"):
            cached_query.clear()
            st.rerun()

    if not rows:
        st.info("Tidak ada tiket dengan status Done QA saat ini.")
        return

    grouped = check_done_qa.group_tickets(rows)
    total = sum(len(v) for v in grouped.values())
    sudah = sum(1 for tickets in grouped.values() for t in tickets if t[5])
    belum = total - sudah

    with col2:
        if st.button("Kirim ke Telegram", key="btn_send_done_qa"):
            message = check_done_qa.build_message(grouped)
            common.send_telegram(message)
            st.success(f"Terkirim ke Telegram ({total} tiket, {belum} belum komen).")
        telegram_bot_caption()

    m1, m2, m3 = st.columns(3)
    with m1, st.container(border=True):
        st.metric("Total Tiket Done QA", total)
    with m2, st.container(border=True):
        st.metric("✅ Sudah Komen", sudah)
    with m3, st.container(border=True):
        st.metric("⚠️ Belum Komen", belum)

    for reporter, tickets in grouped.items():
        st.subheader(reporter)
        for issue_code, title, issue_link, status_changed_at, last_reporter_comment_at, commented in tickets:
            status_wib = status_changed_at.astimezone(JAKARTA_TZ).strftime("%Y-%m-%d %H:%M:%S") if status_changed_at else "-"
            if commented:
                label = f":green[✅ Sudah komen] — [{issue_code}] {title}"
            else:
                label = f":orange[⚠️ Belum komen] — [{issue_code}] {title}"
            with st.expander(label, key=status_expander_key("Done QA", f"doneqa_{issue_code}")):
                st.markdown(f"[Buka tiket]({issue_link})")
                st.write(f"Jadi Done QA: {status_wib} WIB")
                if commented:
                    comment_wib = last_reporter_comment_at.astimezone(JAKARTA_TZ).strftime("%Y-%m-%d %H:%M:%S")
                    st.write(f"Komentar terakhir reporter: {comment_wib} WIB")
                    st.success("Reporter sudah komen setelah status Done QA — siap dicek untuk rilis.")
                else:
                    if last_reporter_comment_at:
                        comment_wib = last_reporter_comment_at.astimezone(JAKARTA_TZ).strftime("%Y-%m-%d %H:%M:%S")
                        st.write(f"Komentar terakhir reporter: {comment_wib} WIB (sebelum status jadi Done QA)")
                    else:
                        st.write("Reporter belum pernah komen di tiket ini.")
                    st.warning("Reporter belum komen sejak status jadi Done QA — belum memenuhi syarat rilis.")


FOLLOWUP_CATEGORIES = {
    "Semua": (0, None, "Tiket Mangkrak & Warning"),
    "🔥 Mangkrak (≥ 24 jam)": (24, None, "Tiket Mangkrak > 24 Jam"),
    "⏳ Warning (< 24 jam)": (0, 24, "Tiket Warning < 24 Jam"),
}


def page_followup(current_user_email):
    key_prefix = "followup"
    st.header("Tiket Mangkrak & Warning")
    st.caption(
        "Tiket yang statusnya belum berubah sejak terakhir diubah. 🔥 Mangkrak = sudah 24 jam "
        "atau lebih, perlu segera di-follow-up. ⏳ Warning = kurang dari 24 jam, mulai dipantau. "
        "Reporter dengan 2 tiket atau lebih bisa dikirimi satu pesan WA gabungan."
    )

    category = st.radio(
        "Kategori", list(FOLLOWUP_CATEGORIES), horizontal=True, key=f"category_{key_prefix}"
    )
    min_hours, max_hours, telegram_title = FOLLOWUP_CATEGORIES[category]

    selected_statuses = st.multiselect(
        "Filter status",
        DASHBOARD_STATUS_OPTIONS,
        default=DASHBOARD_STATUS_OPTIONS,
        key=f"statuses_{key_prefix}",
    )
    if not selected_statuses:
        st.warning("Pilih minimal 1 status.")
        return

    with st.spinner("Memuat data tiket..."):
        rows = cached_query(
            check_stale_tickets.QUERY, {"statuses": tuple(selected_statuses)}
        )

    reporter_options = sorted({r[0] or "(Tanpa Reporter)" for r in rows})
    assignee_options = sorted({r[1] or "(Tanpa Assignee)" for r in rows})

    col_f1, col_f2 = st.columns(2)
    with col_f1:
        selected_reporters = multiselect_with_reset(
            "Filter reporter", reporter_options, key=f"reporters_{key_prefix}"
        )
    with col_f2:
        selected_assignees = multiselect_with_reset(
            "Filter assignee (programmer)", assignee_options, key=f"assignees_{key_prefix}"
        )

    rows = [
        r
        for r in rows
        if (r[0] or "(Tanpa Reporter)") in selected_reporters
        and (r[1] or "(Tanpa Assignee)") in selected_assignees
    ]

    grouped = check_stale_tickets.group_by_elapsed(
        rows, min_hours=min_hours, max_hours=max_hours
    )
    with st.spinner("Memuat detail tiket..."):
        phone_map = {}
        saved_phone_map = {}
        followups_by_code = {}
        signed_urls_by_path = {}
        wa_log_by_code = {}
        if grouped:
            phone_map = cached_phone_map()
            saved_phone_map = cached_reporter_phones()
            all_issue_codes = tuple(
                t[0] for tickets in grouped.values() for t in tickets
            )
            followups_by_code = cached_followups_batch(all_issue_codes)
            all_storage_paths = tuple(
                p[1] for proofs in followups_by_code.values() for p in proofs if p[1]
            )
            signed_urls_by_path = cached_signed_urls_batch(all_storage_paths)
            wa_log_by_code = cached_wa_log_batch(all_issue_codes)

    col1, col2 = st.columns(2)
    with col1:
        if st.button("🔄 Refresh data", key=f"refresh_{key_prefix}"):
            cached_query.clear()
            cached_phone_map.clear()
            cached_followups_batch.clear()
            cached_signed_urls_batch.clear()
            cached_reporter_phones.clear()
            cached_wa_log_batch.clear()
            clear_proof_state()
            st.rerun()
    with col2:
        if grouped and st.button("Kirim Ringkasan ke Telegram", key=f"btn_send_{key_prefix}"):
            message = check_stale_tickets.build_message(
                grouped, selected_statuses, title=telegram_title
            )
            common.send_telegram(message)
            total = sum(len(v) for v in grouped.values())
            st.success(f"Terkirim ke Telegram ({total} tiket, {len(grouped)} reporter).")
        telegram_bot_caption()

    if not grouped:
        st.info("Tidak ada tiket untuk kategori dan filter ini.")
        return

    for reporter, tickets in grouped.items():
        st.subheader(reporter)
        if len(tickets) >= 2:
            render_bulk_wa(reporter, tickets, current_user_email, phone_map, saved_phone_map)
        for issue_code, title, status, issue_link, days, hours, minutes in tickets:
            ticket_proofs = followups_by_code.get(issue_code, [])
            ticket_wa_log = wa_log_by_code.get(issue_code, [])
            badge = "🔥" if days >= 1 else "⏳"
            base_label = f"{badge} [{issue_code}] {title} - {status} (H+{days}h {hours}j {minutes}m)"
            render_followup_section(
                issue_code,
                current_user_email,
                initial_proofs=ticket_proofs,
                initial_signed_urls=signed_urls_by_path,
                initial_wa_log=ticket_wa_log,
                wa_context={
                    "reporter": reporter,
                    "title": title,
                    "status": status,
                    "issue_link": issue_link,
                    "days": days,
                    "hours": hours,
                    "minutes": minutes,
                },
                phone_map=phone_map,
                saved_phone_map=saved_phone_map,
                base_label=base_label,
            )


HISTORY_PAGE_SIZE = 10


def page_history(current_user_email):
    st.header("Riwayat Follow-up")
    st.caption(
        "Semua tiket yang pernah ada bukti follow-up, termasuk yang statusnya "
        "sudah berubah / tidak lagi mangkrak."
    )

    if st.button("🔄 Refresh data", key="refresh_history"):
        cached_history_codes.clear()
        cached_query.clear()
        cached_followups_batch.clear()
        cached_signed_urls_batch.clear()
        cached_wa_log_batch.clear()
        clear_proof_state()
        st.session_state["history_page"] = 0
        st.rerun()

    with st.spinner("Memuat riwayat..."):
        issue_codes = cached_history_codes()
        if not issue_codes:
            st.info("Belum ada riwayat follow-up.")
            return

    total_items = len(issue_codes)
    total_pages = max(1, (total_items + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE)

    if "history_page" not in st.session_state:
        st.session_state["history_page"] = 0
    st.session_state["history_page"] = min(st.session_state["history_page"], total_pages - 1)
    current_page = st.session_state["history_page"]

    start = current_page * HISTORY_PAGE_SIZE
    page_codes = issue_codes[start : start + HISTORY_PAGE_SIZE]

    with st.spinner("Memuat detail tiket..."):
        ticket_rows = cached_query(TICKET_LOOKUP_QUERY, {"codes": list(page_codes)})
        ticket_info = {row[0]: row[1:] for row in ticket_rows}

        followups_by_code = cached_followups_batch(tuple(page_codes))
        all_storage_paths = tuple(
            p[1] for proofs in followups_by_code.values() for p in proofs if p[1]
        )
        signed_urls_by_path = cached_signed_urls_batch(all_storage_paths)
        wa_log_by_code = cached_wa_log_batch(tuple(page_codes))

    for issue_code in page_codes:
        info = ticket_info.get(issue_code)
        if info:
            title, status, issue_link = info
            label = f"[{issue_code}] {title} — Status saat ini: {status}"
        else:
            status, issue_link = None, None
            label = f"[{issue_code}] (tiket tidak ditemukan di Tulip, mungkin sudah dihapus)"
        with st.expander(label, key=status_expander_key(status, f"hist_{issue_code}") if status else None):
            if issue_link:
                st.markdown(f"[Buka tiket]({issue_link})")
            render_followup_section(
                issue_code,
                current_user_email,
                initial_proofs=followups_by_code.get(issue_code, []),
                initial_signed_urls=signed_urls_by_path,
                initial_wa_log=wa_log_by_code.get(issue_code, []),
            )

    st.divider()
    col_prev, col_info, col_next = st.columns([1, 2, 1])
    with col_prev:
        if st.button("⬅️ Sebelumnya", disabled=current_page == 0, key="history_prev"):
            st.session_state["history_page"] -= 1
            st.rerun()
    with col_info:
        st.write(f"Halaman {current_page + 1} dari {total_pages} ({total_items} tiket)")
    with col_next:
        if st.button("Berikutnya ➡️", disabled=current_page >= total_pages - 1, key="history_next"):
            st.session_state["history_page"] += 1
            st.rerun()


def page_summary():
    st.header("Summary")
    st.caption("Ringkasan jumlah tiket per status, total per reporter.")

    if st.button("🔄 Refresh data", key="refresh_summary"):
        cached_query.clear()
        st.rerun()

    with st.spinner("Memuat data..."):
        rows = cached_query(SUMMARY_QUERY, {"statuses": tuple(DASHBOARD_STATUS_OPTIONS)})

    reporter_options = sorted({r[1] or "(Tanpa Reporter)" for r in rows})

    col_f1, col_f2 = st.columns(2)
    with col_f1:
        selected_statuses = multiselect_with_reset(
            "Filter status", DASHBOARD_STATUS_OPTIONS, key="summary_statuses"
        )
    with col_f2:
        selected_reporters = multiselect_with_reset(
            "Filter reporter", reporter_options, key="summary_reporters"
        )

    rows = [
        r
        for r in rows
        if r[2] in selected_statuses and (r[1] or "(Tanpa Reporter)") in selected_reporters
    ]

    by_status = defaultdict(lambda: defaultdict(list))
    for total_subtasks, reporter, status, story_hour in rows:
        reporter = reporter or "(Tanpa Reporter)"
        by_status[status][reporter].append((total_subtasks or 0, story_hour or 0))

    def summarize(ticket_lists):
        tickets = [t for v in ticket_lists for t in v]
        return len(tickets), sum(t[0] for t in tickets), sum(t[1] for t in tickets)

    grand_main, grand_subtask, grand_hours = summarize(
        v for reporter_data in by_status.values() for v in reporter_data.values()
    )
    with st.container(border=True):
        st.metric(
            "Total Semua Status",
            f"{grand_main} Tiket",
            f"{grand_subtask} Subtask · {grand_hours} SH",
            delta_color="off",
        )

    # Three boxes per row: six side by side cut off "N Tiket" and the subtask/SH line.
    for row_start in range(0, len(selected_statuses), 3):
        row_statuses = selected_statuses[row_start : row_start + 3]
        for col, status in zip(st.columns(3), row_statuses):
            total_main, total_subtask, total_hours = summarize(by_status.get(status, {}).values())
            with col, st.container(border=True, key=status_box_key(status)):
                st.metric(
                    status,
                    f"{total_main} Tiket",
                    f"{total_subtask} Subtask · {total_hours} SH",
                    delta_color="off",
                )

    for status in selected_statuses:
        reporter_data = by_status.get(status, {})
        with st.expander(f"Lihat per reporter — {status}", key=status_expander_key(status, "summary")):
            if reporter_data:
                reporters_sorted = sorted(reporter_data.items())
                for i in range(0, len(reporters_sorted), 4):
                    chunk = reporters_sorted[i : i + 4]
                    cols = st.columns(4)
                    for c, (reporter, tickets) in zip(cols, chunk):
                        main_count, subtask_count, hours = summarize([tickets])
                        with c:
                            st.write(f"**{reporter}**")
                            st.caption(f"{main_count} tiket, {subtask_count} subtask, {hours} SH")
            else:
                st.caption("Tidak ada tiket.")

    render_weekly_flow()


FLOW_RANGE_OPTIONS = ["Hari ini", "7 hari terakhir", "1 bulan terakhir", "Atur tanggal sendiri"]
STUCK_STATUSES = ["Ready For QA", "Revision", "Pending QA"]


def render_weekly_flow():
    st.divider()
    st.subheader("Alur QA")
    st.caption(
        "Tiket parent per hari: berapa yang masuk Ready For QA, berapa yang jadi Done QA, "
        "dan berapa yang ngambang (masuk Ready For QA, Revision, atau Pending QA hari itu "
        "dan sampai sekarang statusnya belum berubah sama sekali)."
    )

    today = datetime.now(JAKARTA_TZ).date()
    range_choice = st.radio(
        "Periode",
        FLOW_RANGE_OPTIONS,
        index=1,
        horizontal=True,
        key="flow_range",
    )
    if range_choice == "Hari ini":
        first_day, last_day = today, today
    elif range_choice == "7 hari terakhir":
        first_day, last_day = today - timedelta(days=6), today
    elif range_choice == "1 bulan terakhir":
        first_day, last_day = today - timedelta(days=29), today
    else:
        picked = st.date_input(
            "Pilih rentang tanggal",
            value=(today - timedelta(days=6), today),
            max_value=today,
            format="DD/MM/YYYY",
            key="flow_custom_range",
        )
        if not isinstance(picked, (list, tuple)) or len(picked) != 2:
            st.info("Pilih tanggal awal dan tanggal akhir.")
            return
        first_day, last_day = picked

    days = [first_day + timedelta(days=i) for i in range((last_day - first_day).days + 1)]
    start = datetime.combine(first_day, time.min, JAKARTA_TZ)
    end = datetime.combine(last_day + timedelta(days=1), time.min, JAKARTA_TZ)

    with st.spinner("Memuat alur QA..."):
        rows = cached_query(WEEKLY_FLOW_QUERY, {"start": start, "end": end})

    ready = defaultdict(dict)
    done = defaultdict(dict)
    stuck = defaultdict(dict)
    for (
        code, reporter, link, to_status, ts, current, last_change,
        subtask_count, subtask_points, parent_points,
    ) in rows:
        d = ts.astimezone(JAKARTA_TZ).date()
        # Story hour lives in story_points; subtasks carry it reliably, parents often don't.
        story_hour = subtask_points if subtask_count else (parent_points or 0)
        ticket = (reporter, link, subtask_count, story_hour, to_status)
        if to_status == "Done QA":
            done[d][code] = ticket
            continue
        if to_status == "Ready For QA":
            ready[d][code] = ticket
        if current == to_status and last_change == ts:
            stuck[d][code] = ticket

    def totals(bucket, day_list):
        tickets = [t for d in day_list for t in bucket[d].values()]
        return len(tickets), sum(t[2] for t in tickets), sum(t[3] for t in tickets)

    def cell(bucket, d):
        n, subs, hours = totals(bucket, [d])
        return f"{n} ({subs} subtask · {hours} SH)" if n else "0"

    # Average over working days so empty weekends don't drag it down.
    workdays = [d for d in days if d.weekday() < 5] or days

    def fmt(x):
        s = f"{x:.1f}"
        return (s[:-2] if s.endswith(".0") else s).replace(".", ",")

    def averages(bucket):
        n, subs, hours = totals(bucket, days)
        k = len(workdays)
        return n / k, subs / k, hours / k

    for col, label, bucket in zip(
        st.columns(3),
        ["Masuk Ready For QA", "Jadi Done QA", "Ngambang"],
        [ready, done, stuck],
    ):
        n, subs, hours = totals(bucket, days)
        avg_n, avg_subs, avg_hours = averages(bucket)
        with col, st.container(border=True):
            st.metric(label, f"{n} Tiket", f"{subs} Subtask · {hours} Story Hour", delta_color="off")
            st.caption(
                f"Rata-rata per hari kerja: {fmt(avg_n)} tiket · "
                f"{fmt(avg_subs)} subtask · {fmt(avg_hours)} SH"
            )
            if bucket is stuck and n:
                per_status = defaultdict(int)
                for d in days:
                    for t in stuck[d].values():
                        per_status[t[4]] += 1
                st.caption(
                    " · ".join(
                        f"{s}: {per_status[s]}"
                        for s in STUCK_STATUSES
                        if per_status[s]
                    )
                )

    def avg_cell(bucket):
        avg_n, avg_subs, avg_hours = averages(bucket)
        return f"{fmt(avg_n)} ({fmt(avg_subs)} subtask · {fmt(avg_hours)} SH)"

    if len(days) > 1:
        series = {"Masuk Ready For QA": ready, "Jadi Done QA": done, "Ngambang": stuck}
        # Plain-text day labels in an explicit order: real dates get shifted a day by the
        # server/browser timezone conversion, and a time axis adds ticks like "12 PM".
        label_fmt = "%d %b" if first_day.year == last_day.year else "%d %b %Y"
        day_labels = [d.strftime(label_fmt) for d in days]
        flow_df = pd.DataFrame(
            [
                {
                    "Tanggal": d.strftime(label_fmt),
                    "Hari": f"{HARI_ID[d.weekday()]}, {d.strftime('%d %b %Y')}",
                    "Kategori": label,
                    "Jumlah": len(bucket[d]),
                }
                for d in days
                for label, bucket in series.items()
            ]
        )
        flow_chart = (
            alt.Chart(flow_df)
            .mark_line(point=True)
            .encode(
                x=alt.X(
                    "Tanggal:O",
                    sort=day_labels,
                    title=None,
                    axis=alt.Axis(labelAngle=0 if len(days) <= 10 else -45),
                ),
                y=alt.Y("Jumlah:Q", title="Jumlah tiket parent"),
                color=alt.Color(
                    "Kategori:N",
                    scale=alt.Scale(domain=list(series), range=["#3b82f6", "#22c55e", "#f97316"]),
                    legend=alt.Legend(orient="bottom", title=None),
                ),
                tooltip=[
                    alt.Tooltip("Hari:N", title="Tanggal"),
                    alt.Tooltip("Kategori:N"),
                    alt.Tooltip("Jumlah:Q"),
                ],
            )
            .properties(height=300)
        )
        st.altair_chart(flow_chart, width="stretch")

    table = [
        {
            "Tanggal": f"{HARI_ID[d.weekday()]}, {d.strftime('%d %b')}",
            "Masuk Ready For QA": cell(ready, d),
            "Jadi Done QA": cell(done, d),
            "Ngambang": cell(stuck, d),
        }
        for d in days
    ]
    if len(days) > 1:
        table.append(
            {
                "Tanggal": f"Rata-rata/hari kerja ({len(workdays)} hari)",
                "Masuk Ready For QA": avg_cell(ready),
                "Jadi Done QA": avg_cell(done),
                "Ngambang": avg_cell(stuck),
            }
        )
    st.dataframe(table, hide_index=True, width="stretch")
    st.caption(
        "SH = Story Hour (jumlah story point subtask; parent tanpa subtask pakai story point "
        "parent). Rata-rata dihitung per hari kerja (Senin–Jumat) dalam periode yang dipilih."
    )

    total_stuck = totals(stuck, days)[0]
    with st.expander(f"Lihat tiket yang ngambang ({total_stuck})"):
        if not total_stuck:
            st.caption("Tidak ada tiket yang ngambang.")
        for d in days:
            if not stuck[d]:
                continue
            age = (today - d).days
            st.write(f"**{HARI_ID[d.weekday()]}, {d.strftime('%d %b')}** (sudah {age} hari)")
            for code, (reporter, link, subs, hours, status) in stuck[d].items():
                st.markdown(
                    f"- [{code}]({link}) {status_badge(status)} — "
                    f"{html.escape(reporter or '(Tanpa Reporter)')} · {subs} subtask · {hours} SH",
                    unsafe_allow_html=True,
                )


def page_admin(admin_email):
    st.header("Admin - Aktivasi User Dashboard")
    st.caption("Cari user dari database Lavender, lalu aktifkan/nonaktifkan akses dashboard ini.")

    query = st.text_input("Cari user (nama/email)")
    if query:
        with st.spinner("Mencari user..."):
            try:
                results = lavender_auth.search_users(query)
            except Exception as e:
                show_lavender_connection_error(e)
                return
        if not results:
            st.info("Tidak ditemukan.")
        activation_map = {e: a for e, _, a in backend.list_activations()}
        for uid, name, email in results:
            activated = activation_map.get(email, False)
            col1, col2, col3 = st.columns([3, 3, 2])
            col1.write(name)
            col2.write(email)
            label = "Nonaktifkan" if activated else "Aktifkan"
            if col3.button(label, key=f"toggle_{email}"):
                backend.set_activation(email, name, not activated, admin_email)
                st.rerun()

    st.divider()
    st.subheader("User yang sudah aktif")
    active_rows = [r for r in backend.list_activations() if r[2]]
    if not active_rows:
        st.caption("Belum ada user yang diaktifkan selain admin.")
    for email, name, _ in active_rows:
        st.write(f"- {name} ({email})")


def _parse_hhmm(value, fallback):
    try:
        hour, minute = value.split(":")
        return time(int(hour), int(minute))
    except (AttributeError, ValueError):
        return fallback


def page_settings(admin_email):
    st.header("Pengaturan")
    st.caption(
        "Atur jadwal auto-kirim Reminder QA dan Report Rekap ke Telegram. "
        "Jadwal ini dijalankan oleh GitHub Actions (cek berkala), bukan oleh app Streamlit ini — "
        "jadi tetap jalan walau tidak ada yang buka dashboard ini."
    )

    settings = backend.get_all_settings()

    st.subheader("Reminder QA Otomatis")
    reminder_enabled = st.checkbox(
        "Aktifkan auto-kirim Reminder QA",
        value=settings.get("reminder_auto_enabled") == "true",
        key="set_reminder_enabled",
    )
    reminder_time = st.time_input(
        "Jam kirim (WIB)",
        value=_parse_hhmm(settings.get("reminder_auto_time"), time(9, 0)),
        key="set_reminder_time",
    )

    st.divider()
    st.subheader("Report Rekap Otomatis")
    report_enabled = st.checkbox(
        "Aktifkan auto-kirim Report Rekap",
        value=settings.get("report_auto_enabled") == "true",
        key="set_report_enabled",
    )
    report_time = st.time_input(
        "Jam kirim (WIB)",
        value=_parse_hhmm(settings.get("report_auto_time"), time(16, 0)),
        key="set_report_time",
    )

    st.divider()
    if st.button("💾 Simpan Pengaturan"):
        backend.set_setting(
            "reminder_auto_enabled", "true" if reminder_enabled else "false", admin_email
        )
        backend.set_setting("reminder_auto_time", reminder_time.strftime("%H:%M"), admin_email)
        backend.set_setting(
            "report_auto_enabled", "true" if report_enabled else "false", admin_email
        )
        backend.set_setting("report_auto_time", report_time.strftime("%H:%M"), admin_email)
        st.success("Pengaturan tersimpan.")

    last_reminder = settings.get("reminder_last_sent_date")
    last_report = settings.get("report_last_sent_date")
    if last_reminder or last_report:
        st.caption("Tanggal terakhir ditandai terkirim:")
        if last_reminder:
            st.write(f"- Reminder QA: {last_reminder}")
        if last_report:
            st.write(f"- Report Rekap: {last_report}")

    st.divider()
    st.subheader("Riwayat Auto-Send")
    st.caption("Catatan tiap kali GitHub Actions mengecek & mengeksekusi jadwal ini.")
    if st.button("🔄 Refresh riwayat", key="refresh_auto_send_log"):
        st.rerun()

    label_map = {"reminder": "Reminder QA", "report": "Report Rekap"}
    status_icon = {"sent": "✅ Terkirim", "skipped_no_tickets": "⏭️ Skip (tidak ada tiket)"}

    def _render_log_rows(rows):
        for send_type, ticket_count, status, sent_at in rows:
            sent_at_wib = sent_at.astimezone(JAKARTA_TZ)
            status_label = status_icon.get(status, f"❌ {status}")
            count_label = f" — {ticket_count} tiket" if ticket_count else ""
            st.write(
                f"- {sent_at_wib.strftime('%Y-%m-%d %H:%M:%S')} WIB — "
                f"{label_map.get(send_type, send_type)}: {status_label}{count_label}"
            )

    st.caption("7 riwayat terbaru:")
    log_rows = backend.get_auto_send_log(limit=7)
    if not log_rows:
        st.info("Belum ada riwayat auto-send.")
    else:
        _render_log_rows(log_rows)

    failed_rows = backend.get_failed_auto_send_log(limit=7)
    if failed_rows:
        st.caption("⚠️ 7 riwayat gagal terbaru:")
        _render_log_rows(failed_rows)


def main():
    if "user" not in st.session_state:
        st.session_state.user = None

    if not st.session_state.user:
        token = st.query_params.get(SESSION_PARAM)
        if token:
            with st.spinner("Memuat sesi..."):
                session = backend.get_session(token)
            if session:
                email, name = session
                if lavender_auth.is_admin(email) or backend.is_activated(email):
                    st.session_state.user = {
                        "email": email,
                        "name": name,
                        "is_admin": lavender_auth.is_admin(email),
                    }
            if not st.session_state.user:
                st.query_params.pop(SESSION_PARAM, None)

    if not st.session_state.user:
        login_form()
        return

    user = st.session_state.user
    inject_status_styles()
    st.sidebar.write(f"Login sebagai **{user['name']}**")
    st.sidebar.caption(user["email"])
    if st.sidebar.button("Logout"):
        token = st.query_params.get(SESSION_PARAM)
        if token:
            backend.delete_session(token)
        st.query_params.pop(SESSION_PARAM, None)
        st.session_state.user = None
        st.rerun()

    pages = {
        "Tiket": [
            st.Page(page_reminder, title="Reminder QA", icon="📋", url_path="reminder", default=True),
            st.Page(page_report, title="Report Rekap", icon="📊", url_path="report"),
            st.Page(page_summary, title="Summary", icon="📈", url_path="summary"),
            st.Page(page_done_qa, title="Done QA", icon="✅", url_path="done-qa"),
        ],
        "Follow Up": [
            st.Page(
                lambda: page_followup(user["email"]),
                title="Tiket Mangkrak & Warning",
                icon="🔥",
                url_path="mangkrak",
            ),
            st.Page(
                lambda: page_history(user["email"]),
                title="Riwayat Follow-up",
                icon="🕑",
                url_path="riwayat",
            ),
        ],
    }
    if user["is_admin"]:
        pages["Admin"] = [
            st.Page(
                lambda: page_admin(user["email"]),
                title="Aktivasi User",
                icon="👤",
                url_path="admin-aktivasi",
            ),
            st.Page(
                lambda: page_settings(user["email"]),
                title="Pengaturan",
                icon="⚙️",
                url_path="pengaturan",
            ),
        ]

    nav = st.navigation(pages)
    nav.run()


main()
