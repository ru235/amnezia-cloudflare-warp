#!/usr/bin/env python3
# Daily report: renders a dashboard PNG and (optionally) sends it to Telegram.
#
# Works without Telegram: if /etc/warp-telegram.env is missing or has no token,
# the image is still generated and its path is printed.
import csv
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch
from matplotlib.ticker import MaxNLocator

BG = "#0b1020"
CARD = "#141b2d"
EDGE = "#243049"
WHITE = "#e8eefc"
MUTED = "#8b98b8"
GREEN = "#22c55e"
RED = "#ef4444"
CYAN = "#22d3ee"
AMBER = "#f59e0b"

plt.rcParams["font.family"] = "DejaVu Sans"

STATE_DIR = "/var/lib/warp-monitor"
HIST = os.path.join(STATE_DIR, "history.csv")
STATE = os.path.join(STATE_DIR, "state.env")
IPLOG = os.path.join(STATE_DIR, "ipv4.log")
CONF = "/etc/warp-monitor.conf"
TG_ENV = "/etc/warp-telegram.env"
TSPU_SCRIPT = "/usr/local/sbin/tspu-check.sh"
TSPU_JSON = os.path.join(STATE_DIR, "tspu.json")


def sh(cmd, timeout=30):
    try:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True,
                              timeout=timeout).stdout.strip()
    except Exception:
        return ""


def load_env(path):
    data = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    data[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return data


def plural(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def human_uptime(seconds):
    try:
        seconds = int(float(seconds))
    except Exception:
        return "—"
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d} д {h} ч"
    if h:
        return f"{h} ч {m} мин"
    return f"{m} мин"


def human_age(seconds):
    try:
        seconds = int(seconds)
    except Exception:
        return "—"
    if seconds < 60:
        return "только что"
    if seconds < 3600:
        return f"{seconds // 60} мин назад"
    if seconds < 86400:
        return f"{seconds // 3600} ч назад"
    return f"{seconds // 86400} д назад"


def tcp_ok(ip, port=22, timeout=3):
    import socket
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except Exception:
        return False


def warp_ip(version):
    out = sh(f"curl -{version} -s --connect-timeout 3 --max-time 8 "
             "https://www.cloudflare.com/cdn-cgi/trace")
    for line in out.splitlines():
        if line.startswith("ip="):
            return line.split("=", 1)[1]
    return "—"


def awg_peers():
    """Return (active, total, last_handshake_epoch, last_peer_ip)."""
    name = sh("docker ps --format '{{.Names}}' | grep '^amnezia-awg' | head -1")
    if not name:
        return 0, 0, 0, "-"
    dump = sh(f"docker exec {name} awg show all dump")
    now = time.time()
    active = total = 0
    best = 0
    best_peer = "-"
    for line in dump.splitlines():
        parts = line.split("\t")
        if len(parts) != 9:
            continue
        total += 1
        try:
            hs = int(parts[5])
        except ValueError:
            continue
        if hs > 0:
            if hs > best:
                best, best_peer = hs, parts[4]
            if now - hs < 180:
                active += 1
    return active, total, best, best_peer


def ipv4_changes():
    """Count IPv4 changes in the last 24h, 7 days and all time."""
    now = int(time.time())
    day_start = now - 86400
    week_start = now - 7 * 86400
    counts = {"day": 0, "week": 0, "all": 0}
    prev = None
    try:
        with open(IPLOG, encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                try:
                    ts = int(parts[0])
                except ValueError:
                    continue
                ip = parts[-1]
                if prev is not None and ip != prev:
                    counts["all"] += 1
                    if ts >= day_start:
                        counts["day"] += 1
                    if ts >= week_start:
                        counts["week"] += 1
                prev = ip
    except FileNotFoundError:
        pass
    return counts


def system_metrics():
    cpu = sh("awk -v l=\"$(awk '{print $1}' /proc/loadavg)\" -v n=\"$(nproc)\" "
             "'BEGIN { if (n<1) n=1; p=(l/n)*100; if (p>100) p=100; printf \"%d\", p }'") or "0"
    net = sh("awk '$1 != \"lo:\" {gsub(\":\", \"\", $1); rx += $2; tx += $10} "
             "END {printf \"%d %d\", rx+0, tx+0}' /proc/net/dev")
    try:
        cpu = int(cpu)
    except ValueError:
        cpu = 0
    try:
        rx, tx = (int(x) for x in net.split())
    except (ValueError, TypeError):
        rx, tx = 0, 0
    return cpu, rx, tx


def format_bytes(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "—"
    units = ("Б", "КБ", "МБ", "ГБ", "ТБ")
    idx = 0
    while value >= 1024 and idx < len(units) - 1:
        value /= 1024
        idx += 1
    return f"{value:.0f} {units[idx]}" if idx == 0 else f"{value:.1f} {units[idx]}"


def local_status(cfg):
    warp_ok = "Connected" in sh("warp-cli --accept-tos status")
    containers = sh("docker ps --format '{{.Names}}'")
    awg = [c for c in containers.splitlines() if c.startswith("amnezia-awg")]
    try:
        with open("/proc/uptime") as f:
            uptime = f.read().split()[0]
    except Exception:
        uptime = "0"
    disk = sh("df --output=pcent / | tail -1 | tr -dc '0-9'") or "0"
    peers, peers_total, last_hs, last_peer = awg_peers()
    chg = ipv4_changes()
    cpu, rx_bytes, tx_bytes = system_metrics()
    return {
        "name": cfg.get("SELF_NAME", "Server"),
        "ip": cfg.get("SELF_IP", ""),
        "online": True,
        "warp_ok": warp_ok,
        "warp4": warp_ip(4) if warp_ok else "—",
        "warp6": warp_ip(6) if warp_ok else "—",
        "amnezia": ", ".join(awg) if awg else "не запущена",
        "uptime": human_uptime(uptime),
        "disk": int(disk),
        "peers": peers,
        "total": peers_total,
        "last_hs": last_hs,
        "last_peer": last_peer,
        "chg": chg["day"],
        "chg7": chg["week"],
        "chg_all": chg["all"],
        "cpu": cpu,
        "rx_bytes": rx_bytes,
        "tx_bytes": tx_bytes,
    }


REMOTE_CMD = r"""
echo "WARP=$(warp-cli --accept-tos status | tr '\n' ' ')"
echo "W4=$(curl -4 -s --max-time 8 https://www.cloudflare.com/cdn-cgi/trace | awk -F= '/^ip=/{print $2}')"
echo "W6=$(curl -6 -s --max-time 8 https://www.cloudflare.com/cdn-cgi/trace | awk -F= '/^ip=/{print $2}')"
echo "AWG=$(docker ps --format '{{.Names}}' | grep '^amnezia-awg' | tr '\n' ' ')"
echo "DISK=$(df --output=pcent / | tail -1 | tr -dc '0-9')"
echo "CPU=$(awk -v l=\"$(awk '{print \$1}' /proc/loadavg)\" -v n=\"$(nproc)\" 'BEGIN { if (n<1) n=1; p=(l/n)*100; if (p>100) p=100; printf \"%d\", p }')"
echo "NET=$(awk '$1 != \"lo:\" {gsub(\":\", \"\", \$1); rx += \$2; tx += \$10} END {printf \"%d %d\", rx+0, tx+0}' /proc/net/dev)"
echo "UP=$(cut -d' ' -f1 /proc/uptime)"
C=$(docker ps --format '{{.Names}}' | grep '^amnezia-awg' | head -1)
D=$(docker exec "$C" awg show all dump 2>/dev/null)
echo "ONL=$(printf '%s\n' "$D" | awk -v now=$(date +%s) 'NF==9 && $6>0 && (now-$6)<180 {c++} END{print c+0}')"
echo "TOT=$(printf '%s\n' "$D" | awk 'NF==9 {c++} END{print c+0}')"
echo "HS=$(printf '%s\n' "$D" | awk 'NF==9 && $6>0 && $6>m {m=$6} END{print m+0}')"
echo "HSP=$(printf '%s\n' "$D" | awk 'NF==9 && $6>0 && $6>m {m=$6; p=$5} END{print (p?p:"-")}')"
echo "CHG=$(awk -v now=$(date +%s) 'NF>=3 { ip=$NF; ts=$1+0; if (prev != "" && ip != prev) { all++; if (ts >= now-86400) day++; if (ts >= now-604800) week++ } prev=ip } END { printf "%d %d %d", day+0, week+0, all+0 }' /var/lib/warp-monitor/ipv4.log 2>/dev/null)"
"""


def peer_status(cfg):
    peer_ip = cfg.get("PEER_IP", "")
    if not peer_ip:
        return None
    data = {
        "name": cfg.get("PEER_NAME", "Peer"),
        "ip": peer_ip,
        "online": tcp_ok(peer_ip),
        "warp_ok": False,
        "warp4": "—",
        "warp6": "—",
        "amnezia": "—",
        "uptime": "—",
        "disk": 0,
        "peers": 0,
        "total": 0,
        "last_hs": 0,
        "last_peer": "-",
        "chg": 0,
        "chg7": 0,
        "chg_all": 0,
        "cpu": 0,
        "rx_bytes": 0,
        "tx_bytes": 0,
        "ssh": False,
    }
    if not data["online"]:
        return data
    key = "/root/.ssh/id_ed25519_monitor"
    ssh_base = (f"ssh -i {key} -o BatchMode=yes -o ConnectTimeout=8 "
                f"-o StrictHostKeyChecking=accept-new root@{peer_ip}")
    out = sh(f"{ssh_base} 'bash -s' <<'EOF'\n{REMOTE_CMD}\nEOF", timeout=40)
    if "WARP=" not in out:
        return data
    data["ssh"] = True
    for line in out.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k == "WARP":
            data["warp_ok"] = "Connected" in v
        elif k == "W4":
            data["warp4"] = v or "—"
        elif k == "W6":
            data["warp6"] = v or "—"
        elif k == "AWG":
            data["amnezia"] = v or "не запущена"
        elif k == "DISK":
            data["disk"] = int(v or 0)
        elif k == "CPU":
            data["cpu"] = int(v or 0)
        elif k == "NET":
            parts = v.split()
            if len(parts) == 2:
                data["rx_bytes"], data["tx_bytes"] = (int(x or 0) for x in parts)
        elif k == "UP":
            data["uptime"] = human_uptime(v or 0)
        elif k == "ONL":
            data["peers"] = int(v or 0)
        elif k == "TOT":
            data["total"] = int(v or 0)
        elif k == "HS":
            data["last_hs"] = int(v or 0)
        elif k == "HSP":
            data["last_peer"] = v or "-"
        elif k == "CHG":
            parts = v.split()
            if len(parts) == 3:
                data["chg"], data["chg7"], data["chg_all"] = (int(x or 0) for x in parts)
    return data


def read_history():
    rows = []
    try:
        with open(HIST, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    rows.append({
                        "ts": int(row["ts"]),
                        "peer_ok": int(row["peer_ok"]),
                        "peer_ms": int(row["peer_ms"]),
                        "warp_ok": int(row["warp_ok"]),
                        "awg_ok": int(row["awg_ok"]),
                        "disk": int(row["disk"]),
                        "peers": int(row.get("peers") or 0),
                        "total": int(row.get("total") or 0),
                        "warp4": (row.get("warp4") or "").strip(),
                        "cpu": int(row.get("cpu") or 0),
                        "rx_bytes": int(row.get("rx_bytes") or 0),
                        "tx_bytes": int(row.get("tx_bytes") or 0),
                    })
                except Exception:
                    continue
    except FileNotFoundError:
        pass
    return rows[-24 * 60:]


def read_state():
    state = {}
    try:
        with open(STATE, encoding="utf-8") as f:
            for line in f:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    state[k] = v
    except FileNotFoundError:
        pass
    return state


def card(fig, x, y, w, h, title, subtitle, ok, lines, availability):
    ax = fig.add_axes([x, y, w, h])
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")
    ax.add_patch(FancyBboxPatch((0.01, 0.02), 0.98, 0.96,
                                boxstyle="round,pad=0.008,rounding_size=0.05",
                                facecolor=CARD, edgecolor=EDGE, linewidth=1.2,
                                transform=ax.transAxes))
    color = GREEN if ok else RED
    ax.plot(0.065, 0.86, "o", color=color, markersize=11, transform=ax.transAxes)
    ax.text(0.10, 0.855, title, color=WHITE, fontsize=18, fontweight="bold",
            va="center", transform=ax.transAxes)
    ax.text(0.10, 0.755, subtitle, color=MUTED, fontsize=10,
            va="center", transform=ax.transAxes)
    ax.plot([0.06, 0.94], [0.69, 0.69], color=EDGE, lw=1, transform=ax.transAxes)
    ypos = 0.585
    step = 0.43 / max(1, len(lines) - 1)
    for label, value, vcolor in lines:
        ax.text(0.06, ypos, label, color=MUTED, fontsize=11.5, va="center", transform=ax.transAxes)
        ax.text(0.30, ypos, value, color=vcolor, fontsize=15, va="center",
                transform=ax.transAxes, fontweight="bold")
        ypos -= step
    ax.plot([0.06, 0.94], [0.045, 0.045], color=EDGE, lw=7,
            solid_capstyle="round", transform=ax.transAxes)
    fill = 0.88 * max(0.0, min(100.0, availability)) / 100.0
    if fill > 0:
        bar_color = GREEN if availability > 99 else (AMBER if availability > 80 else RED)
        ax.plot([0.06, 0.06 + fill], [0.045, 0.045], color=bar_color, lw=7,
                solid_capstyle="round", transform=ax.transAxes)
    ax.text(0.94, 0.092, f"доступность 24ч · {availability:.0f}%", color=MUTED,
            fontsize=9, ha="right", transform=ax.transAxes)


def online_label(st):
    if not st.get("ssh", True) or not st.get("total"):
        return "—"
    return f"{st['peers']} из {st['total']}"


def ipv4_label(st):
    return st["warp4"]


def changes_label(st):
    return (f"24ч {st.get('chg', 0)} · 7д {st.get('chg7', 0)} · "
            f"всё {st.get('chg_all', 0)}")


def activity_label(st):
    if not st.get("last_hs"):
        return "клиентов ещё не было"
    return f"клиент {human_age(time.time() - st['last_hs'])}"


def traffic_label(st):
    return f"↓ {format_bytes(st.get('rx_bytes', 0))} · ↑ {format_bytes(st.get('tx_bytes', 0))}"


def server_lines(st, color_missing):
    return [
        ("WARP", "Connected" if st["warp_ok"] else "Disconnected",
         GREEN if st["warp_ok"] else RED),
        ("IPv4", ipv4_label(st), WHITE),
        ("Онлайн", online_label(st), GREEN if st["peers"] else MUTED),
        ("CPU", f"{st.get('cpu', 0)}%", AMBER if st.get('cpu', 0) >= 70 else WHITE),
        ("Трафик", traffic_label(st), WHITE),
        ("Диск", f"{st['disk']}%", RED if st["disk"] >= 90 else WHITE),
    ]


def build_dashboard(cfg, me, peer, history, state):
    now = datetime.now()
    fig = plt.figure(figsize=(7.2, 11.2), dpi=150, facecolor=BG)

    fig.text(0.06, 0.982, "VPN INFRASTRUCTURE", color=CYAN, fontsize=10, fontweight="bold")
    fig.text(0.06, 0.940, "Ежедневный отчёт", color=WHITE, fontsize=27, fontweight="bold")
    fig.text(0.94, 0.982, now.strftime("%d.%m.%Y"), color=WHITE, fontsize=12, ha="right")
    fig.text(0.94, 0.952, cfg.get("REPORT_TIME", "08:00 MSK"), color=MUTED, fontsize=10, ha="right")

    peer_total = len(history)
    peer_up = sum(1 for r in history if r["peer_ok"])
    peer_pct = (peer_up / peer_total * 100) if peer_total else 0
    me_pct = 100.0 if me["warp_ok"] and "amnezia" in me["amnezia"] else 0.0

    me_sub = f"{me['ip']} · основной сервер"
    card(fig, 0.06, 0.690, 0.88, 0.230, me["name"], me_sub,
         True, server_lines(me, RED), me_pct)

    if peer is not None:
        if peer["online"]:
            peer_lines = server_lines(peer, MUTED)
        else:
            since = int(state.get("PEER_SINCE", "0") or 0)
            down_for = int(time.time()) - since if since else 0
            down_label = human_uptime(down_for) if down_for >= 60 else "только что обнаружен"
            peer_lines = [
                ("Состояние", "недоступен", RED),
                ("Простой", down_label, AMBER),
                ("Порт 22", "нет ответа", RED),
                ("Диск", "—", MUTED),
            ]
        peer_sub = peer["ip"]
        card(fig, 0.06, 0.435, 0.88, 0.230, peer["name"], peer_sub,
             peer["online"], peer_lines, peer_pct)

    # --- compact charts -------------------------------------------------------
    now_dt = datetime.now()

    def style(ax):
        ax.set_facecolor(CARD)
        for spine in ax.spines.values():
            spine.set_color(EDGE)
        ax.tick_params(colors=MUTED, labelsize=7, length=2)
        ax.grid(axis="y", color=EDGE, linewidth=0.55, alpha=0.65)
        ax.set_axisbelow(True)
        ax.set_xlim(now_dt - timedelta(hours=24), now_dt)
        ax.xaxis.set_major_locator(mdates.HourLocator(interval=12))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))

    def peak_label(ax, times, values, color, suffix="", integer=False):
        valid = [(t, v) for t, v in zip(times, values)
                 if v is not None and v >= 0]
        if not valid:
            return
        peak_time, peak = max(valid, key=lambda item: item[1])
        label = f"пик {peak:.0f}{suffix}" if integer else f"пик {peak:.1f}{suffix}"
        ax.scatter([peak_time], [peak], color=color, s=16, zorder=5)
        ax.annotate(label, (peak_time, peak), xytext=(5, 5),
                    textcoords="offset points", color=WHITE, fontsize=7)

    def chart(ax, title, values, color, ylabel="", integer=False, fill=False):
        style(ax)
        ax.set_title(title, color=WHITE, fontsize=9.5, loc="left", pad=5)
        if ylabel:
            ax.set_ylabel(ylabel, color=MUTED, fontsize=7)
        if not history:
            ax.text(0.5, 0.45, "нет данных", color=MUTED, fontsize=9,
                    ha="center", va="center", transform=ax.transAxes)
            return
        times = [datetime.fromtimestamp(r["ts"]) for r in history]
        valid = [v for v in values if v is not None]
        top = max(valid) if valid else 1
        ax.set_ylim(0, max(1, top * 1.25))
        if fill:
            ax.fill_between(times, 0, values, color=color, alpha=0.14, step="post")
            ax.step(times, values, color=color, linewidth=1.5, where="post")
        else:
            ax.plot(times, values, color=color, linewidth=1.5)
        peak_label(ax, times, values, color, ylabel, integer)

    chart_w = 0.405
    left = 0.06
    right = 0.535
    row_top = 0.265
    row_bottom = 0.080
    chart_h = 0.135
    times = [datetime.fromtimestamp(r["ts"]) for r in history]
    onl = [r["peers"] for r in history]
    cpu_values = [r.get("cpu", 0) for r in history]

    axu = fig.add_axes([left, row_top, chart_w, chart_h])
    chart(axu, "Пользователи онлайн", onl, CYAN, "чел.", integer=True, fill=True)
    axu.yaxis.set_major_locator(MaxNLocator(integer=True, nbins=3))

    axcpu = fig.add_axes([right, row_top, chart_w, chart_h])
    chart(axcpu, "Нагрузка CPU", cpu_values, AMBER, "%", integer=True)

    if peer is not None:
        lat = [r["peer_ms"] if r["peer_ok"] else None for r in history]
        axlat = fig.add_axes([left, row_bottom, chart_w, chart_h])
        chart(axlat, f"Задержка · {peer['name'].split(' / ')[0]}", lat, CYAN, "мс")
        traffic = []
        for i, row in enumerate(history):
            if i == 0:
                traffic.append(0)
                continue
            dt = max(1, row["ts"] - history[i - 1]["ts"])
            delta = max(0, (row.get("rx_bytes", 0) + row.get("tx_bytes", 0)) -
                        (history[i - 1].get("rx_bytes", 0) + history[i - 1].get("tx_bytes", 0)))
            traffic.append(delta * 8 / dt / 1_000_000)
        axtraffic = fig.add_axes([right, row_bottom, chart_w, chart_h])
        chart(axtraffic, "Трафик", traffic, GREEN, "Мбит/с")
    else:
        axtraffic = fig.add_axes([left, row_bottom, chart_w, chart_h])
        traffic = []
        for i, row in enumerate(history):
            if i == 0:
                traffic.append(0)
                continue
            dt = max(1, row["ts"] - history[i - 1]["ts"])
            delta = max(0, (row.get("rx_bytes", 0) + row.get("tx_bytes", 0)) -
                        (history[i - 1].get("rx_bytes", 0) + history[i - 1].get("tx_bytes", 0)))
            traffic.append(delta * 8 / dt / 1_000_000)
        chart(axtraffic, "Трафик", traffic, GREEN, "Мбит/с")

    fig.text(0.06, 0.025, "Cloudflare WARP · ротация IPv6 ежедневно · алерты при простое > 5 мин",
             color=MUTED, fontsize=8.5)
    fig.text(0.94, 0.025, now.strftime("%H:%M UTC"), color=MUTED, fontsize=8.5, ha="right")

    os.makedirs(STATE_DIR, exist_ok=True)
    path = os.path.join(STATE_DIR, f"report-{now.strftime('%Y%m%d-%H%M')}.png")
    fig.savefig(path, facecolor=BG)
    plt.close(fig)
    return path


def report_keyboard():
    return json.dumps({"inline_keyboard": [
        [{"text": "📋 Подробности", "callback_data": "report_details"},
         {"text": "🌐 WARP", "callback_data": "warp"}],
        [{"text": "👥 Клиенты", "callback_data": "report_clients"},
         {"text": "🔄 Обновить", "callback_data": "report"}],
        [{"text": "⬅️ В меню", "callback_data": "menu"}],
    ]}, ensure_ascii=False)


def send_photo(token, chat, path, caption):
    return subprocess.run([
        "curl", "-4", "-s", "--max-time", "90", "-X", "POST",
        f"https://api.telegram.org/bot{token}/sendPhoto",
        "-F", f"chat_id={chat}",
        "-F", f"photo=@{path}",
        "--form-string", f"caption={caption}",
        "--form-string", "parse_mode=HTML",
        "--form-string", f"reply_markup={report_keyboard()}",
    ], capture_output=True, text=True).stdout


def send_text(token, chat, text):
    return subprocess.run([
        "curl", "-4", "-s", "--max-time", "30", "-X", "POST",
        f"https://api.telegram.org/bot{token}/sendMessage",
        "--data-urlencode", f"chat_id={chat}",
        "--data-urlencode", "parse_mode=HTML",
        "--data-urlencode", f"text={text}",
    ], capture_output=True, text=True).stdout


def online_suffix(st):
    if not st.get("ssh", True) or not st.get("total"):
        return ""
    return f" · 👥 {st['peers']}/{st['total']}"


def server_caption(st, dot="🟢"):
    if not st["online"]:
        return f"🔴 <b>{st['name']}</b>: недоступен"
    text = (f"{dot} <b>{st['name']}</b>: WARP {'on' if st['warp_ok'] else 'off'}, "
            f"IPv4 <code>{st['warp4']}</code>{online_suffix(st)}")
    return text


def server_block(st):
    if not st["online"]:
        return "🖥 " + st["name"] + "\n  🔴 недоступен"
    lines = ["🖥 " + st["name"]]
    lines.append("  WARP: " + ("on" if st["warp_ok"] else "off") + " · IPv4 " + st["warp4"])
    if st.get("total"):
        hs = human_age(time.time() - st["last_hs"]) if st.get("last_hs") else "—"
        lines.append("  👥 " + str(st["peers"]) + "/" + str(st["total"]) + " клиентов · 🕒 " + hs)
    if st.get("chg") or st.get("chg7") or st.get("chg_all"):
        lines.append("  🔄 смены IPv4: " + str(st.get("chg", 0)) + " / " + str(st.get("chg7", 0)) + " / " + str(st.get("chg_all", 0)) + " (24ч / 7д / всё)")
    return "\n".join(lines)


def tspu_status(cfg):
    """Return a human-readable TSPU section for the Telegram caption."""
    if cfg.get("TSPU_ENABLE", "0") != "1":
        return ""
    if not os.path.exists(TSPU_SCRIPT):
        return "🛡 <b>ТСПУ</b>: скрипт не установлен"
    sh(f"{TSPU_SCRIPT} --fresh", timeout=200)
    try:
        with open(TSPU_JSON, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return "🛡 <b>ТСПУ</b>: нет данных (проверка не удалась)"
    results = data.get("results") or []
    if not results:
        return "🛡 <b>ТСПУ</b>: нет результатов"

    names = {
        cfg.get("SELF_IP"): cfg.get("SELF_NAME", "Server"),
        cfg.get("PEER_IP"): cfg.get("PEER_NAME", "Peer"),
        cfg.get("SERVER1_IP"): cfg.get("SERVER1_NAME", "Server 1"),
        cfg.get("SERVER2_IP"): cfg.get("SERVER2_NAME", "Server 2"),
    }
    lines = ["🛡 <b>ТСПУ</b>"]
    unknown_reason = ""
    for item in results:
        ip = item.get("ip", "?")
        name = names.get(ip) or ip
        status = item.get("status")
        detail = (item.get("detail") or "").strip()
        if status == "blocked":
            mark = "🔴 заблокирован"
        elif status == "not_blocked":
            mark = "✅ не заблокирован"
        elif status == "unknown":
            mark = "⚪ не проверено"
            unknown_reason = unknown_reason or detail
            detail = ""
        else:
            mark = f"⚪ {status or 'неизвестно'}"
        line = f"{name}: {mark}"
        if detail:
            line += f" — {detail}"
        lines.append(line)

    meta = []
    if data.get("source"):
        meta.append(data["source"])
    hop = data.get("dpi_hop")
    if hop not in (None, 0, "0"):
        meta.append(f"DPI hop {hop}")
    if data.get("remote"):
        try:
            age = max(0, int(time.time()) - int(data.get("ts") or 0))
            meta.append(f"проверено {human_age(age)}")
        except (TypeError, ValueError):
            pass
    if meta:
        lines.append(f"<i>Источник: {'; '.join(meta)}</i>")
    if unknown_reason:
        lines.append(f"<i>{unknown_reason}</i>")
    elif not data.get("remote") and not cfg.get("TSPU_PROBE_HOST"):
        lines.append("<i>Локальная проверка: российский ТСПУ виден только из сети РФ.</i>")
    return "\n".join(lines)


def main():
    dry = "--dry-run" in sys.argv[1:] or "--print" in sys.argv[1:]
    cfg = load_env(CONF)
    tg = load_env(TG_ENV)
    token = tg.get("TG_TOKEN", "")
    chat = tg.get("TG_CHAT", "")

    me = local_status(cfg)
    peer = peer_status(cfg)
    history = read_history()
    state = read_state()

    path = build_dashboard(cfg, me, peer, history, state)

    caption = f"📊 <b>VPN · {datetime.now().strftime('%d.%m.%Y')}</b>\n\n"
    caption += server_caption(me) + "\n"
    if peer is not None:
        caption += "\n" + server_caption(peer, "🟢" if peer["online"] else "🔴") + "\n"
    caption += "\n<i>Подробности доступны по кнопкам ниже.</i>"

    if dry:
        print(caption)
        print(f"\nchart: {path}")
        return

    if not token or not chat:
        print(f"Telegram is not configured, report saved: {path}")
        return

    result = send_photo(token, chat, path, caption)
    if '"ok":true' not in result:
        send_text(token, chat, caption + "\n\n⚠️ График не отправлен, смотрите лог.")

    reports = sorted(
        (os.path.join(STATE_DIR, f) for f in os.listdir(STATE_DIR) if f.startswith("report-")),
        key=os.path.getmtime,
    )
    for old in reports[:-7]:
        try:
            os.remove(old)
        except OSError:
            pass

    with open(os.path.join(STATE_DIR, "last-report.txt"), "w", encoding="utf-8") as f:
        f.write(caption + "\n")
    print(result)


if __name__ == "__main__":
    main()
