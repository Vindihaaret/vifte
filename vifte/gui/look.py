"""Utseende uten GTK, så det kan testes: fargetokens, fargetone, status og oversikt."""

HEAT_STEPS = (50.0, 65.0, 80.0)   # grenser mellom cool, mild, warm og hot (°C)
HEAT_NAMES = ("cool", "mild", "warm", "hot")
HEAT_MARGIN = 2.0                 # så tonen ikke blafrer når temperaturen ligger på en grense
CALM_BELOW, HOT_FROM = 60.0, 80.0

# Fargetokens fra designspesifikasjonen (docs/redesign/README.md, seksjon 2). Lastes som @define-color,
# så de samme navnene gjelder i lys og mørk modus og kan slås opp fra Cairo-tegningen i graph.py.
ACCENT_FG = "#1D1D1F"
PALETTE = {
    "dark": {
        "vifte_cpu": "#7AA2D2", "vifte_cpu_surface": "#34506E",
        "vifte_gpu": "#D29A6C", "vifte_gpu_surface": "#9A6236",
        "vifte_neutral": "#DCDEE3", "vifte_neutral_surface": "#4A505C", "vifte_idle": "alpha(#DCDEE3, 0.38)",
        "vifte_accent": "#F0A400", "vifte_accent_text": "#F5B83D",
        "vifte_emergency_line": "#FF7B7B",
        "vifte_text": "#F5F5F7", "vifte_sub": "#B4B8C2",
        "vifte_sidebar": "alpha(white, 0.075)", "vifte_card": "alpha(white, 0.055)",
        "vifte_fill": "alpha(white, 0.08)", "vifte_track": "alpha(white, 0.10)", "vifte_line": "alpha(white, 0.09)",
        "vifte_selected": "alpha(#F0A400, 0.20)",
    },
    "light": {
        "vifte_cpu": "#2F5A8A", "vifte_cpu_surface": "#34506E",
        "vifte_gpu": "#9A5B26", "vifte_gpu_surface": "#9A6236",
        "vifte_neutral": "#2E3138", "vifte_neutral_surface": "#5B616C", "vifte_idle": "alpha(#2E3138, 0.32)",
        "vifte_accent": "#C47F00", "vifte_accent_text": "#8F5D00",
        "vifte_emergency_line": "#C01C28",
        "vifte_text": "#1D1D1F", "vifte_sub": "#55585E",
        "vifte_sidebar": "alpha(white, 0.62)", "vifte_card": "alpha(white, 0.66)",
        "vifte_fill": "alpha(black, 0.055)", "vifte_track": "alpha(black, 0.08)", "vifte_line": "alpha(black, 0.08)",
        "vifte_selected": "alpha(#C47F00, 0.16)",
    },
}
STATUS_COLORS = {"vifte_calm": "#2EC27E", "vifte_warm": "#E5A50A", "vifte_hot": "#E66100",
                 "vifte_emergency": "#E01B24",
                 "vifte_status_fg": "#1D1D1F"}   # symbolet på grønn og gul flate (hvitt gir bare ca. 2:1)


def palette_css(dark, css_vars=False, own_accent=True):
    """CSS med fargetokens. own_accent: Vifte-oransje som aksent; ellers følger aksenten skrivebordet
    (GNOME 47 / libadwaita ≥ 1.6), og Vifte sine aksenttokens peker på den.
    css_vars: GTK ≥ 4.16, der libadwaita (≥ 1.6) leser aksenten fra CSS-variabler i stedet for @define-color."""
    colors = {**PALETTE["dark" if dark else "light"], **STATUS_COLORS}
    if not own_accent:
        colors["vifte_accent"] = "@accent_bg_color"
        colors["vifte_accent_text"] = "@accent_color"
        colors["vifte_selected"] = f"alpha(@accent_bg_color, {0.20 if dark else 0.16})"
    lines = [f"@define-color {name} {value};" for name, value in colors.items()]
    if own_accent:
        accent, text = colors["vifte_accent"], colors["vifte_accent_text"]
        lines += [f"@define-color accent_bg_color {accent};", f"@define-color accent_color {text};",
                  f"@define-color accent_fg_color {ACCENT_FG};"]
        if css_vars:
            lines.append(f":root {{ --accent-bg-color: {accent}; --accent-color: {text}; "
                         f"--accent-fg-color: {ACCENT_FG}; }}")
    return "\n".join(lines) + "\n"


# Temperaturkortene på Oversikt (designspesifikasjonen, beslutning 14)
BOARD_PREFIXES = ("/lpc/", "/hwmon/asusec/", "/hwmon/asus_wmi_sensors/")
DISK_PREFIXES = ("/nvme/", "/hdd/")
DISK_VENDORS = {"samsung", "wd", "wdc", "western", "digital", "crucial", "kingston", "seagate", "sk", "hynix",
                "intel", "micron", "sabrent", "corsair", "toshiba", "kioxia", "adata", "xpg", "lexar", "solidigm",
                "hitachi", "hgst", "sandisk", "teamgroup", "patriot", "pny", "gigabyte", "msi", "transcend",
                "ssd", "nvme"}


def _temps(sensors):
    return [s for s in sensors if s.get("kind") == "temperature"]


def board_sensors(sensors):
    """Temperatursensorer fra hovedkortbrikkene."""
    return [s for s in _temps(sensors) if s["id"].startswith(BOARD_PREFIXES)]


def board_choice(sensors, saved=None):
    """Sensoren Hovedkort-kortet viser: brukerens valg hvis den finnes, ellers «Motherboard»,
    «SYSTIN» eller første hovedkortsensor."""
    if saved and any(s["id"] == saved for s in _temps(sensors)):
        return saved
    board = board_sensors(sensors)
    for name in ("motherboard", "systin"):
        hit = next((s for s in board if s["name"].lower() == name), None)
        if hit:
            return hit["id"]
    return board[0]["id"] if board else None


def disk_names(hardware):
    """(fullt navn, kort navn) fra gruppetittelen, f.eks. «NVMe 1 (Samsung SSD 990 PRO 2TB)» →
    («Samsung SSD 990 PRO 2TB», «990 PRO 2TB»). Kortnavnet er uten produsent."""
    inner = hardware[hardware.find("(") + 1:hardware.rfind(")")] if "(" in hardware and ")" in hardware else hardware
    full = inner.strip() or hardware
    words = full.split()
    while len(words) > 1 and words[0].lower() in DISK_VENDORS:
        words.pop(0)
    return full, " ".join(words)


def disks(sensors):
    """Én oppføring per disk – den første temperatursensoren (som regel «Composite») – som
    {"id", "full", "short"}."""
    out, seen = [], set()
    for s in _temps(sensors):
        hw = s.get("hardware", "")
        if s["id"].startswith(DISK_PREFIXES) and hw not in seen:
            seen.add(hw)
            full, short = disk_names(hw)
            out.append({"id": s["id"], "full": full, "short": short})
    return out


def disk_selection(disk_list, values, mode="hottest", pick=None):
    """Diskene Lagring-kortet viser. mode: «hottest» (standard), «all» eller «pick» (pick = sensor-id).
    values: {sensor-id: temperatur eller None}."""
    if not disk_list:
        return []
    if mode == "all":
        return list(disk_list)
    if mode == "pick":
        hit = [d for d in disk_list if d["id"] == pick]
        if hit:
            return hit
    known = [d for d in disk_list if values.get(d["id"]) is not None]
    return [max(known, key=lambda d: values[d["id"]])] if known else [disk_list[0]]


CPU_PREFIXES = ("/amdcpu/", "/intelcpu/")
GPU_PREFIXES = ("NVApiWrapper/", "/gpu-amd/", "/gpu-intel/", "/gpu-nvidia/")


def group_kind(ids):
    """Identiteten til en gruppe på Kontroller/Hastigheter/Sensorer ut fra id-ene i den:
    «cpu», «gpu», «board», «disk» eller «other». Bestemmer ikon og farge (designspesifikasjonen, seksjon 2)."""
    ids = [i or "" for i in ids]
    for kind, prefixes in (("cpu", CPU_PREFIXES), ("gpu", GPU_PREFIXES), ("board", BOARD_PREFIXES),
                           ("disk", DISK_PREFIXES)):
        if any(i.startswith(prefixes) for i in ids):
            return kind
    return "other"


def clamp_point(points, i, temp, value, value_max=100.0):
    """Ny verdi for punkt i i en sortert kurve, redigert i punktmerkene (beslutning 12):
    temperaturen holdes mellom nabopunktene, så punktene ikke bytter rekkefølge, og verdien
    mellom 0 og value_max (100 % eller maks RPM)."""
    if i > 0:
        temp = max(temp, points[i - 1][0])
    if i < len(points) - 1:
        temp = min(temp, points[i + 1][0])
    return temp, min(max(value, 0.0), value_max)


def new_point(points, selected=None, x_range=(20.0, 120.0), value_max=100.0):
    """Punktet «Legg til punkt» setter inn: midt mellom det valgte og neste punkt, ellers midt i det
    største mellomrommet. points er sortert. None når det ikke er plass (under 2 °C mellom punktene)."""
    if not points:
        return round((x_range[0] + x_range[1]) / 2), round(value_max / 2)
    if len(points) == 1:
        x, y = points[0]
        return (x + 10 if x + 10 <= x_range[1] else x - 10), y
    gaps = [b[0] - a[0] for a, b in zip(points, points[1:])]
    i = selected if selected is not None and selected < len(gaps) and gaps[selected] >= 2 else gaps.index(max(gaps))
    if gaps[i] < 2:
        return None
    (x0, y0), (x1, y1) = points[i], points[i + 1]
    return round((x0 + x1) / 2), round((y0 + y1) / 2)


def neighbours(items, item):
    """(forrige, neste) i listen, None i hver ende – målene for «Flytt opp» og «Flytt ned»."""
    if item not in items:
        return None, None
    i = items.index(item)
    return (items[i - 1] if i else None), (items[i + 1] if i + 1 < len(items) else None)


HISTORY_RANGES = (5, 10, 30)      # minutter å velge mellom i temperaturgrafen på Oversikt
LIVE_KEEP = 600                   # sekundmålinger vinduet tar vare på selv (10 minutter)


def history_ticks(minutes):
    """Minuttene tidsaksen merkes med, fra eldst til nå: 5 → 5, 4 … 0; 10 → 10, 8 … 0; 30 → 30, 20, 10, 0."""
    step = 1 if minutes <= 5 else 2 if minutes <= 10 else 10
    return list(range(minutes, -1, -step))


def merge_history(t, series, live_t, live_series):
    """Fletter tjenestens historikk (et punkt hvert 5. sekund) med vinduets egne sekundmålinger:
    tjenestens punkter brukes fram til den første sekundmålingen, deretter sekundmålingene.
    series og live_series: {navn: verdier}. Gir (tidspunkter, {navn: verdier})."""
    cut = live_t[0] if live_t else float("inf")
    keep = [i for i, x in enumerate(t) if x < cut]
    out = {}
    for name in set(series) | set(live_series):
        old = series.get(name) or []
        new = live_series.get(name) or []
        out[name] = ([old[i] if i < len(old) else None for i in keep]
                     + [new[i] if i < len(new) else None for i in range(len(live_t))])
    return [t[i] for i in keep] + list(live_t), out


def heat_step(temp, previous=None, emergency=False):
    """Fargetonen for vinduet. Går ned først når temperaturen er HEAT_MARGIN under grensen."""
    if emergency:
        return "emergency"
    if temp is None:
        return None
    step = sum(temp >= limit for limit in HEAT_STEPS)
    if previous in HEAT_NAMES:
        old = HEAT_NAMES.index(previous)
        if step == old - 1 and temp >= HEAT_STEPS[old - 1] - HEAT_MARGIN:
            return previous
    return HEAT_NAMES[step]


def temp_status(temp, emergency=False):
    """Status for CPU- eller GPU-kortet: ("calm"|"warm"|"hot"|"emergency") eller None."""
    if temp is None:
        return None
    if emergency:
        return "emergency"
    return "calm" if temp < CALM_BELOW else "warm" if temp < HOT_FROM else "hot"


def fan_summary(control_state):
    """(snitt av styrte vifter i prosent eller None, antall styrte, antall pumper)."""
    pumps = sum(1 for st in control_state.values() if st.get("pump"))
    outs = [st["out"] for st in control_state.values() if st.get("out") is not None and not st.get("pump")]
    return (sum(outs) / len(outs) if outs else None), len(outs), pumps


def safety_state(state):
    """Det viktigste å si om sikkerheten akkurat nå."""
    failsafe = state.get("failsafe") or {}
    if failsafe.get("active"):
        return "emergency"
    if any(st.get("hw_error") or st.get("error") for st in (state.get("control_state") or {}).values()):
        return "hardware"
    if (state.get("sensor_lost") or {}).get("controls"):
        return "sensor_lost"
    if state.get("paused"):
        return "paused"
    return "ok" if failsafe.get("enabled") else "no_emergency"
