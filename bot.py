#!/usr/bin/env python3
"""
Bot Telegram per le gare e gli affidamenti del Politecnico di Bari (TuttoGare).

Ad ogni esecuzione (avviata ogni 5 minuti da cron-job.org via GitHub Actions):
  1. legge i comandi ricevuti dal bot (/start, /stop, /ultimo, /stato);
  2. legge le ultime gare dalla tabella JSON del portale;
  3. per ogni gara non ancora vista scarica il dettaglio e invia un messaggio
     con le informazioni essenziali, i link e i documenti scaricabili;
  4. facoltativo (NOTIFY_STATUS=1): avvisa quando cambia lo stato di una gara;
  5. salva lo stato in state.json.

Variabili d'ambiente:
  TELEGRAM_TOKEN     token del bot (da @BotFather)                       [obbligatoria]
  TELEGRAM_CHAT_ID   chat id separati da virgola                         [facoltativa]
                     se assente, riceve le notifiche chi scrive /start al bot
  TUTTOGARE_BASE     default https://poliba.tuttogare.it
  STATE_FILE         default state.json
  TABLE_LENGTH       quante gare leggere dall'elenco, default 100
  MAX_NEW_PER_RUN    default 10 (le altre vanno al giro successivo)
  SEND_FILES         default 1 (0 = solo messaggio, senza documenti)
  NOTIFY_STATUS      default 0 (1 = avvisa quando cambia lo stato di una gara)
  LISTEN_SECONDS     default 0; se > 0 resta in ascolto dei comandi per questi
                     secondi, ricontrollando il portale ogni RECHECK_SECONDS
"""
from __future__ import annotations

import base64
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE = os.environ.get("TUTTOGARE_BASE", "https://poliba.tuttogare.it").rstrip("/")
LIST_URL = f"{BASE}/gare/index.php"
TABLE_URL = f"{BASE}/gare/table.php"
DETAIL_URL = f"{BASE}/gare/dettaglio.php"
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TG_API = os.environ.get("TELEGRAM_API", "https://api.telegram.org")
FIXED_CHATS = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
TABLE_LENGTH = int(os.environ.get("TABLE_LENGTH", "100"))
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "10"))
SEND_FILES = os.environ.get("SEND_FILES", "1") != "0"
NOTIFY_STATUS = os.environ.get("NOTIFY_STATUS", "0") == "1"
LISTEN_SECONDS = int(os.environ.get("LISTEN_SECONDS", "0"))
RECHECK_SECONDS = int(os.environ.get("RECHECK_SECONDS", "300"))
START_TIME = time.time()
TG_MAX_UPLOAD = 49 * 1024 * 1024  # limite Bot API: 50 MB
MAX_SEEN = 1500                   # gare ricordate nello stato
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0 Safari/537.36 GarePoliBot/1.0")

session = requests.Session()
session.headers.update({"User-Agent": UA, "Accept-Language": "it-IT,it;q=0.9"})


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _text(fragment: str) -> str:
    """Testo di un frammento HTML (le celle della tabella contengono HTML)."""
    return _clean(BeautifulSoup(fragment or "", "html.parser").get_text(" "))


# --------------------------------------------------------------------------- #
# Elenco gare (tabella JSON server-side)
# --------------------------------------------------------------------------- #
@dataclass
class Gara:
    codice: str            # chiave univoca (codice del link al dettaglio)
    id: str                # ID mostrato in tabella (diverso dal codice)
    stato: str
    cig: str
    cup: str
    procedura: str
    fase: str
    tipologia: str
    oggetto: str
    valore: str
    pubblicazione: str
    scadenza: str
    beneficiario: str
    # dal dettaglio (riempiti da enrich)
    rup: str = ""
    criterio: str = ""
    bdncp: str = ""
    documenti: list[tuple[str, str]] = field(default_factory=list)

    @property
    def num(self) -> int:
        return int(self.codice)

    @property
    def url(self) -> str:
        return f"{DETAIL_URL}?codice={self.codice}"


def parse_row(row: list) -> Gara | None:
    if len(row) < 10:
        return None
    a = BeautifulSoup(row[5] or "", "html.parser").find("a", href=re.compile(r"codice=\d+"))
    if not a:
        return None
    codice = re.search(r"codice=(\d+)", a["href"]).group(1)
    badge = {}
    for s in a.find_all("small"):
        k, _, v = _clean(s.get_text()).partition(":")
        badge[k.strip().lower()] = v.strip()
    strong = a.find("strong")
    return Gara(
        codice=codice,
        id=_text(row[2]),
        stato=_text(row[1]),
        cig=_text(row[3]),
        cup=_text(row[4]),
        procedura=badge.get("procedura", ""),
        fase=badge.get("fase", ""),
        tipologia=badge.get("tipologia", ""),
        oggetto=_clean(strong.get_text()) if strong else "",
        valore=_text(row[6]),
        pubblicazione=_text(row[7]),
        scadenza=_text(row[8]),
        beneficiario=_text(row[9]),
    )


def fetch_table() -> list[Gara]:
    params = {
        "draw": 1,
        "order[0][column]": 2,          # ordine per ID
        "order[0][dir]": "desc",
        "start": 0,
        "length": TABLE_LENGTH,
        "search[value]": "",
        "stato": "", "procedura": "", "tipologia": "", "criterio": "", "ente": "",
        "somma_urgenza": 0, "finanza_progetto": 0, "pari_opportunita": 0,
    }
    headers = {"Referer": LIST_URL, "X-Requested-With": "XMLHttpRequest",
               "Accept": "application/json, text/javascript, */*; q=0.01"}
    last_err = None
    for tentativo in range(3):
        try:
            r = session.get(TABLE_URL, params=params, headers=headers, timeout=60)
            r.raise_for_status()
            # il server risponde con content-type text/html, ma il corpo è JSON
            j = json.loads(r.content.decode("utf-8", "replace"))
            righe = j.get("data") or []
            if not righe:
                raise RuntimeError(f"nessuna gara nel JSON (recordsTotal={j.get('recordsTotal')})")
            gare = [g for g in (parse_row(x) for x in righe) if g]
            if not gare:
                raise RuntimeError("struttura delle righe cambiata")
            return gare
        except Exception as e:  # noqa: BLE001
            last_err = e
            log(f"errore lettura gare (tentativo {tentativo + 1}/3): {e}")
            time.sleep(5 * (tentativo + 1))
    raise RuntimeError(f"Portale non raggiungibile: {last_err}")


# --------------------------------------------------------------------------- #
# Dettaglio gara
# --------------------------------------------------------------------------- #
LABEL_TO_KEY = {
    "CIG": "cig",
    "CUP": "cup",
    "RUP": "rup",
    "Criterio": "criterio",
    "Valore complessivo": "valore",
    "Pubblicazione": "pubblicazione",
    "Scadenza presentazione": "scadenza",
}
ALL_LABELS = set(LABEL_TO_KEY) | {
    "Procedura", "Tipologia", "Categorie merceologiche", "Lotti", "Link a BDNCP", "Numero",
    "Oggetto", "Descrizione", "Importo base", "Costi della manodopera",
    "Costi di sicurezza non soggetti a ribasso", "Importo di aggiudicazione", "Estremi atto",
    "Aggiudicazione", "Scadenze", "Richiesta chiarimenti", "Apertura offerte", "Allegati",
    "Codice Fiscale", "Denominazione", "Ruolo", "Visualizza partecipanti",
}


def nome_da_url(url: str) -> str:
    """Il parametro filename degli allegati è il nome file in base64."""
    raw = parse_qs(urlparse(url).query).get("filename", [""])[0].replace(" ", "+")
    if not raw:
        return ""
    try:
        return base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
    except Exception:  # noqa: BLE001
        return ""


def parse_detail(page: str) -> tuple[dict, list[tuple[str, str]]]:
    """Legge le coppie etichetta/valore del dettaglio e gli allegati.

    Lavora sulle righe di testo della pagina: è indipendente dalla struttura HTML
    esatta. Un'etichetta seguita da un'altra etichetta ha valore vuoto.
    """
    soup = BeautifulSoup(page, "html.parser")
    for s in soup(["script", "style"]):
        s.decompose()
    righe = [x for x in (_clean(t) for t in soup.get_text("\n").split("\n")) if x]
    info: dict = {}
    for i, riga in enumerate(righe):
        key = LABEL_TO_KEY.get(riga)
        if not key or key in info:
            continue
        nxt = righe[i + 1] if i + 1 < len(righe) else ""
        info[key] = "" if nxt in ALL_LABELS else nxt

    for a in soup.find_all("a", href=True):
        if "anticorruzione" in a["href"] and "bdncp" not in info:
            info["bdncp"] = urljoin(BASE + "/", a["href"])

    allegati: list[tuple[str, str]] = []
    visti: set[str] = set()
    for a in soup.find_all("a", href=True):
        if "allegati/open.php" not in a["href"]:
            continue
        url = urljoin(BASE + "/", a["href"])
        if url in visti:
            continue
        visti.add(url)
        nome = nome_da_url(url) or _clean(a.get_text()) or "allegato"
        allegati.append((nome, url))
    return info, allegati


def enrich(g: Gara) -> None:
    """Riempie i campi che il dettaglio aggiunge alla riga della tabella."""
    try:
        r = session.get(DETAIL_URL, params={"codice": g.codice}, timeout=60)
        r.raise_for_status()
    except requests.RequestException as e:
        log(f"dettaglio {g.codice} non letto: {e}")
        return
    info, allegati = parse_detail(r.content.decode("utf-8", "replace"))
    g.rup = info.get("rup", "")
    g.criterio = info.get("criterio", "")
    g.cig = info.get("cig") or g.cig
    g.cup = info.get("cup") or g.cup
    g.valore = info.get("valore") or g.valore
    g.pubblicazione = info.get("pubblicazione") or g.pubblicazione
    g.scadenza = info.get("scadenza") or g.scadenza
    g.bdncp = info.get("bdncp", "")
    g.documenti = allegati


# --------------------------------------------------------------------------- #
# Stato
# --------------------------------------------------------------------------- #
def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            log(f"state.json illeggibile ({e}), riparto da zero")
    return {"initialized": False, "seen": {}, "subscribers": [], "update_offset": 0}


def save_state(state: dict) -> None:
    seen = state.setdefault("seen", {})
    if len(seen) > MAX_SEEN:
        tenute = sorted(seen, key=int)[-MAX_SEEN:]
        state["seen"] = {k: seen[k] for k in tenute}
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                          encoding="utf-8")


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
class TelegramError(Exception):
    pass


def tg(method: str, data: dict | None = None, files: dict | None = None, timeout: int = 120) -> dict:
    url = f"{TG_API}/bot{TOKEN}/{method}"
    for tentativo in range(5):
        try:
            r = session.post(url, data=data, files=files, timeout=timeout)
        except requests.RequestException as e:
            log(f"telegram {method}: errore di rete {e}")
            time.sleep(3 * (tentativo + 1))
            continue
        try:
            j = r.json()
        except ValueError:
            j = {"ok": False, "description": r.text[:200]}
        if j.get("ok"):
            return j.get("result")
        params = j.get("parameters") or {}
        if r.status_code == 429 and params.get("retry_after"):
            time.sleep(int(params["retry_after"]) + 1)
            continue
        if params.get("migrate_to_chat_id"):
            raise TelegramError(f"MIGRATE:{params['migrate_to_chat_id']}")
        if r.status_code >= 500:
            time.sleep(3 * (tentativo + 1))
            continue
        raise TelegramError(f"{method}: {r.status_code} {j.get('description')}")
    raise TelegramError(f"{method}: troppi tentativi falliti")


def chats(state: dict) -> list[str]:
    return FIXED_CHATS or [str(c) for c in state.get("subscribers", [])]


def h(s: str) -> str:
    return html.escape(s or "", quote=False)


def format_gara(g: Gara) -> str:
    oggetto = g.oggetto if len(g.oggetto) <= 700 else g.oggetto[:700].rsplit(" ", 1)[0] + "…"
    valore = g.valore
    if valore and not valore.startswith("€"):
        valore = f"€ {valore}"
    righe = [
        f"🆕 <b>Gara Poliba · {h(g.id)}</b>  <code>cod. {h(g.codice)}</code>",
        f"📌 <b>{h(g.stato)}</b>" if g.stato else "",
        h(" · ".join(x for x in (g.procedura, g.fase, g.tipologia) if x)),
        "",
        f"📝 {h(oggetto)}",
        "",
        f"💶 Valore: {h(valore) or '—'}",
        f"📅 Pubblicazione: {h(g.pubblicazione) or '—'}"
        + (f" · Scadenza: {h(g.scadenza)}" if g.scadenza else ""),
        f"🏢 Beneficiario: {h(g.beneficiario)}" if g.beneficiario else "",
        f"🔖 CIG: {h(g.cig) or '—'}" + (f" · CUP: {h(g.cup)}" if g.cup else ""),
        f"👤 RUP: {h(g.rup)}" if g.rup else "",
    ]
    if g.documenti:
        righe += ["", f"📎 <b>Documenti ({len(g.documenti)})</b>"]
        for nome, url in g.documenti[:10]:
            righe.append(f"• <a href=\"{h(url)}\">{h(nome)}</a>")
    # campi assenti danno righe vuote: si riducono a una sola separazione
    testo = re.sub(r"\n{3,}", "\n\n", "\n".join(righe))
    return testo if len(testo) <= 4000 else testo[:3990] + "…"


def keyboard(g: Gara) -> str:
    row = [{"text": "🔗 Apri gara", "url": g.url}]
    if g.bdncp:
        row.append({"text": "📊 BDNCP", "url": g.bdncp})
    return json.dumps({"inline_keyboard": [row]})


def send_text(chat: str, text: str, reply_markup: str | None = None, reply_to: int | None = None) -> dict:
    data = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    if reply_markup:
        data["reply_markup"] = reply_markup
    if reply_to:
        data["reply_to_message_id"] = str(reply_to)
        data["allow_sending_without_reply"] = "true"
    return tg("sendMessage", data)


# --------------------------------------------------------------------------- #
# File
# --------------------------------------------------------------------------- #
def safe_name(s: str, maxlen: int = 150) -> str:
    s = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:maxlen].strip() or "documento"


def is_documento(b: bytes) -> bool:
    """Formato riconoscibile come file vero (non firma, non pagina di login)."""
    return (b[:4] == b"%PDF" or b[:4] == b"PK\x03\x04"
            or b[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")


def unwrap_p7m(data: bytes) -> bytes | None:
    """Estrae il contenuto da un file firmato .p7m (anche a doppia busta)."""
    cur = data
    with tempfile.TemporaryDirectory() as td:
        for _ in range(3):
            if is_documento(cur):
                return cur
            src, dst = Path(td, "in"), Path(td, "out")
            src.write_bytes(cur)
            ok = False
            for inform in ("DER", "PEM"):
                for cmd in ("cms", "smime"):
                    if dst.exists():
                        dst.unlink()
                    p = subprocess.run(
                        ["openssl", cmd, "-verify", "-noverify", "-inform", inform,
                         "-in", str(src), "-out", str(dst)],
                        capture_output=True,
                    )
                    if p.returncode == 0 and dst.exists() and dst.stat().st_size > 0:
                        ok = True
                        break
                if ok:
                    break
            if not ok:
                # alcune firme arrivano in base64 senza intestazioni PEM
                try:
                    dec = base64.b64decode(cur, validate=True)
                except Exception:  # noqa: BLE001
                    return None
                if dec[:1] != b"\x30" or dec == cur:
                    return None
                cur = dec
                continue
            cur = dst.read_bytes()
    return cur if is_documento(cur) else None


def download(url: str) -> bytes | None:
    try:
        with session.get(url, timeout=120, stream=True, headers={"Referer": DETAIL_URL}) as r:
            r.raise_for_status()
            chunks, size = [], 0
            for c in r.iter_content(256 * 1024):
                size += len(c)
                if size > 200 * 1024 * 1024:
                    log(f"file troppo grande, salto: {url[:80]}")
                    return None
                chunks.append(c)
            return b"".join(chunks)
    except Exception as e:  # noqa: BLE001
        log(f"download fallito {url[:80]}: {e}")
        return None


def prepare_file(nome: str, url: str) -> tuple[str, bytes, str] | None:
    """Restituisce (nome_file, contenuto, nota) pronto per Telegram, o None."""
    data = download(url)
    if not data:
        return None
    if not is_documento(data) and data[:1] != b"\x30" and not nome.lower().endswith(".p7m"):
        log(f"{nome}: il server non ha restituito un file (forse richiede accesso), salto")
        return None
    filename = safe_name(re.sub(r"(\.p7m)+$", "", nome, flags=re.I))
    nota = ""
    if data[:1] == b"\x30" or nome.lower().endswith(".p7m"):
        inner = unwrap_p7m(data)
        if inner is None:
            filename = safe_name(nome) if nome.lower().endswith(".p7m") else safe_name(nome) + ".p7m"
            nota = "file firmato digitalmente (.p7m), non estratto"
        else:
            data, nota = inner, "estratto dal file firmato .p7m"
    if data[:4] == b"%PDF" and not Path(filename).suffix:
        filename += ".pdf"
    if len(data) > TG_MAX_UPLOAD:
        log(f"{filename}: {len(data) // 1048576} MB, oltre il limite di Telegram")
        return None
    return filename, data, nota


def build_files(g: Gara) -> list[tuple[str, bytes, str]]:
    if not SEND_FILES:
        return []
    out = []
    for nome, url in g.documenti[:15]:
        f = prepare_file(nome, url)
        if f:
            out.append(f)
        time.sleep(0.3)
    return out


def send_files(chat: str, files, reply_to: int | None, cache: dict) -> None:
    for filename, data, nota in files:
        payload = {"chat_id": chat}
        if nota:
            payload["caption"] = nota
        if reply_to:
            payload["reply_to_message_id"] = str(reply_to)
            payload["allow_sending_without_reply"] = "true"
        file_id = cache.get(filename)
        if file_id:  # stesso file già caricato per un'altra chat: riuso il file_id
            payload["document"] = file_id
            tg("sendDocument", payload)
        else:
            res = tg("sendDocument", payload, files={"document": (filename, data)})
            doc = (res or {}).get("document") or {}
            if doc.get("file_id"):
                cache[filename] = doc["file_id"]
        time.sleep(1.1)


# --------------------------------------------------------------------------- #
# Comandi del bot
# --------------------------------------------------------------------------- #
WELCOME = (
    "👋 Ciao! Ti avviso di ogni nuova gara o affidamento pubblicato sul "
    "<a href=\"{portale}\">portale TuttoGare del Politecnico di Bari</a>.\n\n"
    "Controllo il portale ogni 5 minuti circa e ti mando oggetto, stato, valore, date, "
    "CIG, link e documenti.\n\n"
    "Comandi: /ultimo (ultima gara) · /stato · /stop"
)


def handle_updates(state: dict, gare: list[Gara], poll: int = 0) -> None:
    try:
        updates = tg("getUpdates", {"offset": state.get("update_offset", 0), "timeout": poll,
                                    "allowed_updates": json.dumps(["message"])})
    except TelegramError as e:
        log(f"getUpdates: {e}")
        return
    subs = set(str(s) for s in state.get("subscribers", []))
    for u in updates or []:
        state["update_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        text = (msg.get("text") or "").strip()
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        if not chat_id or not text.startswith("/"):
            continue
        cmd = text.split()[0].split("@")[0].lower()
        allowed = not FIXED_CHATS or chat_id in FIXED_CHATS
        try:
            if not allowed:
                send_text(chat_id, "Questo bot è privato.")
                continue
            if cmd == "/start":
                subs.add(chat_id)
                send_text(chat_id, WELCOME.format(portale=h(LIST_URL)))
            elif cmd == "/stop":
                subs.discard(chat_id)
                send_text(chat_id, "🔕 Notifiche disattivate. Scrivi /start per riattivarle.")
            elif cmd == "/stato":
                ultima = max(gare, key=lambda g: g.num) if gare else None
                send_text(
                    chat_id,
                    f"✅ Bot attivo.\nGare lette dal portale: {len(gare)}\n"
                    + (f"Ultima: {h(ultima.id)} (cod. {h(ultima.codice)}) · {h(ultima.stato)}\n" if ultima else "")
                    + f"Ultimo controllo: {time.strftime('%d/%m/%Y %H:%M', time.localtime())}",
                )
            elif cmd == "/ultimo" and gare:
                ultima = max(gare, key=lambda g: g.num)
                enrich(ultima)
                m = send_text(chat_id, format_gara(ultima), keyboard(ultima))
                send_files(chat_id, build_files(ultima), m.get("message_id"), {})
        except TelegramError as e:
            log(f"risposta a {chat_id} fallita: {e}")
    state["subscribers"] = sorted(subs)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    os.environ.setdefault("TZ", "Europe/Rome")
    try:
        time.tzset()
    except AttributeError:
        pass

    state = load_state()
    gare = fetch_table()
    log(f"elenco letto: {len(gare)} gare")

    if not TOKEN:
        log("TELEGRAM_TOKEN mancante: modalità prova, stampo le ultime 2 gare")
        for g in sorted(gare, key=lambda x: x.num)[-2:]:
            enrich(g)
            print("-" * 60)
            print(format_gara(g))
        return 0

    handle_updates(state, gare)

    if not state.get("initialized"):
        seen = state.setdefault("seen", {})
        for g in gare:
            seen[g.codice] = {"id": g.id, "stato": g.stato}
        state["initialized"] = True
        log(f"prima esecuzione: {len(gare)} gare segnate come già viste")
        for chat in chats(state):
            try:
                send_text(chat, f"✅ Bot avviato. Monitoro il portale ({len(gare)} gare attuali): "
                                "da ora ti scrivo a ogni nuova gara. Usa /ultimo per vedere l'ultima.")
            except TelegramError as e:
                log(f"{chat}: {e}")
        save_state(state)
    else:
        process(state, gare)

    listen(state, gare)
    save_state(state)
    return 0


def process(state: dict, gare: list[Gara]) -> None:
    """Invia le nuove gare e gli eventuali cambi di stato."""
    seen: dict = state.setdefault("seen", {})
    destinatari = chats(state)
    nuove = sorted((g for g in gare if g.codice not in seen), key=lambda g: g.num)

    if not destinatari:
        # nessuno a cui scrivere: le gare vengono segnate come viste, così
        # chi si iscrive dopo non riceve una raffica di vecchie notifiche
        for g in nuove:
            seen[g.codice] = {"id": g.id, "stato": g.stato}
        if nuove:
            log(f"nessun destinatario: {len(nuove)} gare segnate come viste")
    else:
        log(f"nuove gare: {len(nuove)}")
        for g in nuove[:MAX_NEW_PER_RUN]:
            enrich(g)
            files = build_files(g)
            cache: dict = {}
            consegnato = False
            for chat in list(destinatari):
                try:
                    m = send_text(chat, format_gara(g), keyboard(g))
                    consegnato = True
                    send_files(chat, files, m.get("message_id"), cache)
                except TelegramError as e:
                    log(f"invio gara {g.codice} a {chat} fallito: {e}")
                    if any(x in str(e) for x in ("blocked", "chat not found", "deactivated")):
                        state["subscribers"] = [s for s in state.get("subscribers", []) if s != chat]
            if consegnato:
                seen[g.codice] = {"id": g.id, "stato": g.stato}
            save_state(state)
        if len(nuove) > MAX_NEW_PER_RUN:
            log(f"{len(nuove) - MAX_NEW_PER_RUN} gare rimandate al prossimo giro")

    # cambi di stato di gare già notificate
    for g in gare:
        prev = seen.get(g.codice)
        if prev is None or prev.get("stato") == g.stato:
            continue
        vecchio = prev.get("stato", "")
        prev["stato"] = g.stato
        if NOTIFY_STATUS and destinatari:
            testo = (f"🔄 <b>Gara Poliba · {h(g.id)}</b> · cambio di stato\n"
                     f"{h(vecchio)} → <b>{h(g.stato)}</b>\n\n📝 {h(g.oggetto[:300])}")
            for chat in destinatari:
                try:
                    send_text(chat, testo, keyboard(g))
                except TelegramError as e:
                    log(f"{chat}: {e}")
    save_state(state)


def listen(state: dict, gare: list[Gara]) -> None:
    """Resta in ascolto dei comandi (long polling) fino a LISTEN_SECONDS dall'avvio."""
    if LISTEN_SECONDS <= 0:
        return
    fine = START_TIME + LISTEN_SECONDS
    prossimo_controllo = time.time() + RECHECK_SECONDS
    log(f"in ascolto dei comandi per {int(fine - time.time())} s")
    while (resto := fine - time.time()) > 5:
        t0 = time.time()
        handle_updates(state, gare, poll=int(min(50, resto - 3)))
        save_state(state)
        if time.time() >= prossimo_controllo:
            try:
                gare[:] = fetch_table()
                process(state, gare)
            except Exception as e:  # noqa: BLE001
                log(f"ricontrollo gare fallito: {e}")
            prossimo_controllo = time.time() + RECHECK_SECONDS
        if time.time() - t0 < 1:
            time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
