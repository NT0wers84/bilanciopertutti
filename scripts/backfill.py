"""
backfill.py — Conti in chiaro — Pieve Emanuele: recupero dello storico (v3).

Ricetta verificata sul portale reale (browser, 2026-07): l'albo espone
l'INTERO archivio storico (7.954 atti dal maggio 2021) tramite
POST eseguiOrdinamentoLista + paginazione eseguiPaginazione.
Il filtro annoRegistrazioneDa (">= anno") restringe la scansione;
il filtro per data è rotto lato server e non va mai usato.

Flusso per run:
  1. scansione archivio (albo + provvedimenti) da anno_min in poi (~5-10 min)
  2. censimento per anno/tipo nel log
  3. elaborazione di max --max-atti spese nuove (dalle più recenti),
     con salvataggio incrementale: rilanciare finché il log non dice
     "ARCHIVIO ESAURITO".

Uso:
  python scripts/backfill.py --max-atti 300 [--anno-min 2021] [--solo-censimento]
"""

import sys
import time
import logging
import argparse
from datetime import datetime

import portale
from estrattore import estrai_dati, verifica_groq
from scraper import carica_archivio, chiavi_note, elabora_spesa, salva

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)  # meno rumore nel log
log = logging.getLogger(__name__)

# (nome, pagina con i form di ricerca/paginazione)
SORGENTI = [
    ("albo", portale.ALBO_URL),
    ("provvedimenti", f"{portale.BASE_URL}/web/trasparenza/papca-g"),
]


def censimento_righe(nome: str, righe: list[dict]) -> None:
    per_anno: dict[int, dict] = {}
    tipi: dict[str, int] = {}
    for r in righe:
        anno = portale.estrai_anno(r)
        per_anno.setdefault(anno, {"totale": 0, "spese": 0})
        per_anno[anno]["totale"] += 1
        if portale.e_spesa(r["tipo"], r.get("oggetto", "")):
            per_anno[anno]["spese"] += 1
        tipi[r["tipo"]] = tipi.get(r["tipo"], 0) + 1
    log.info(f"CENSIMENTO {nome} — {len(righe)} atti:")
    for anno, c in sorted(per_anno.items()):
        log.info(f"  {anno}: {c['totale']} atti, di cui {c['spese']} spese")
    log.info(f"Tipi più frequenti in {nome}:")
    for t, c in sorted(tipi.items(), key=lambda x: -x[1])[:10]:
        marcatore = " ← SPESA" if portale.e_spesa(t) else ""
        log.info(f"  {c:5} × {t!r}{marcatore}")


# Alzare a ogni cambio delle regole di estrazione: le spese con versione
# inferiore vengono rielaborate da --riestrai-tutto.
#   v2: importi testuali, tabelle, beneficiari multipli, pluriennali
#   v3: niente importi inventati quando manca il testo
#   v4: importi da tabelle senza valuta, categorie sempre valorizzate,
#       beneficiari provati dal dettaglio, rimodulazioni segnalate
VERSIONE_ESTRAZIONE = 4


def mappa_url_freschi() -> dict:
    """
    L'URL /display/<id> salvato è stabile ma NON basta a scaricare gli
    allegati: senza il token di sessione la pagina non espone la tabella
    PDF e il testo risulta vuoto. Qui riscansioniamo l'archivio per
    ottenere url_dettaglio freschi (con p_auth valido), indicizzati per
    numero atto.
    """
    mappa = {}
    for nome, url_pagina in SORGENTI:
        righe = portale.ricerca_archivio(url_pagina, anno_da=None)
        for r in righe:
            chiave = (r["numero_raw"], r["oggetto"])
            if r.get("url_dettaglio"):
                mappa[chiave] = r["url_dettaglio"]
    log.info(f"URL freschi disponibili per {len(mappa)} atti")
    return mappa


def riestrai_regex(max_atti: int, tutte: bool = False, incerti: bool = False) -> int:
    """
    Rielabora con Groq le spese archiviate:
      - incerti=True: solo quelle con l'importo marcato dubbio
      - tutte=True:   quelle con versione di estrazione obsoleta
      - altrimenti:   solo quelle col fallback regex (rate limit saturi)

    Vengono SEMPRE rielaborate anche le spese il cui testo non era stato
    recuperato (caratteri_testo == 0): sono quelle su cui il modello aveva
    inventato gli importi.
    """
    archivio = carica_archivio()
    if incerti:
        # L'importo c'è ma la regola applicata non era conclusiva: sono i casi
        # che il sito mostra già come "da verificare". Si riparte dall'atto.
        candidate = [s for s in archivio
                     if s.get("url_atto")
                     and (s.get("importo_incerto") or not s.get("caratteri_testo"))]
        motivo = "importo incerto o testo mancante"
    elif tutte:
        candidate = [s for s in archivio
                     if s.get("url_atto")
                     and s.get("versione_estrazione", 1) < VERSIONE_ESTRAZIONE]
        motivo = "tutte le versioni obsolete"
    else:
        candidate = [s for s in archivio
                     if s.get("url_atto")
                     and (s.get("estrazione") == "regex"
                          or not s.get("caratteri_testo"))]
        motivo = "regex o senza testo"
    log.info(f"Spese da rielaborare: {len(candidate)} ({motivo}) "
             f"— max questo run: {max_atti}")
    if not candidate:
        log.info("Nessuna spesa da rielaborare con questo criterio.")
        return 0

    url_freschi = mappa_url_freschi()
    rielaborate = esiti = 0
    senza_groq = senza_testo = errori = 0
    for s in candidate[:max_atti]:
        esiti += 1
        log.info(f"[{esiti}] {s['numero_raw']} — {s['oggetto'][:60]}")
        try:
            # URL fresco (con token di sessione) se disponibile: senza, gli
            # allegati PDF non sono raggiungibili e il testo resta vuoto
            url = url_freschi.get((s["numero_raw"], s["oggetto"]), s["url_atto"])
            testo = portale.estrai_testo_atto({"url_dettaglio": url},
                                              id_cache=s.get("id"))
            if len(testo.strip()) < 300 and s.get("caratteri_testo"):
                # Il testo c'era quando l'atto è stato estratto, e oggi il
                # portale non lo serve più (le liquidazioni restano sull'albo
                # 15 giorni). I valori di allora vengono da quel testo: si
                # tengono. Il 6 ottobre 2026 questo caso azzerava 38 importi
                # veri, dal 2026/1320 al 2026/1407.
                log.warning(f"  Testo non più disponibile sul portale: tengo i "
                            f"valori estratti quando c'era ({s['caratteri_testo']} char)")
                senza_testo += 1
                continue
            if len(testo.strip()) < 300:
                log.warning(f"  Testo non recuperato ({len(testo)} char): "
                            f"azzero gli importi inventati e vado avanti")
                for campo in ("importo_euro", "importo_testuale", "beneficiari_dettaglio",
                              "importo_primo_anno", "cig", "capitolo_bilancio"):
                    s[campo] = None
                s["importo_e_pluriennale"] = False
                s["durata_anni"] = None
                s["caratteri_testo"] = len(testo)
                s["testo_disponibile"] = False
                senza_testo += 1
                continue
            dati = estrai_dati(testo, s["oggetto"], s.get("tipo_atto", ""))
            if dati["estrazione"] != "groq":
                log.info("  ancora regex (Groq non disponibile), lascio invariato")
                senza_groq += 1
                continue
            for campo in ("beneficiario", "n_beneficiari", "beneficiari_dettaglio",
                          "importo_euro", "importo_testuale", "importo_e_pluriennale",
                          "durata_anni", "importo_primo_anno", "iva_inclusa",
                          "cig", "categoria", "missione_bdap", "capitolo_bilancio",
                          "descrizione_sintetica", "tipo_atto", "estrazione",
                          "e_rimodulazione", "regola_importo", "importo_incerto"):
                s[campo] = dati.get(campo)
            s["versione_estrazione"] = VERSIONE_ESTRAZIONE
            s["testo_disponibile"] = True
            s["caratteri_testo"] = len(testo)
            s["data_elaborazione"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            rielaborate += 1
            log.info(f"  → {s['beneficiario'] or '?'} | "
                     f"{s['importo_euro'] if s['importo_euro'] is not None else '?'} € | "
                     f"{s['categoria']}")
        except Exception as e:
            errori += 1
            log.error(f"  Rielaborazione fallita: {e}")
        if esiti % 25 == 0:
            salva(archivio, [])
        time.sleep(1)
    salva(archivio, [])

    # Il riepilogo dice cosa è stato fatto DAVVERO. Prima si annunciavano come
    # rielaborate anche le spese lasciate intatte perché Groq non rispondeva:
    # un run poteva lavorare quattro minuti, non cambiare niente e chiudere in
    # verde, senza che nessuno se ne accorgesse.
    log.info("")
    log.info(f"ESITO: {rielaborate} spese rielaborate su {esiti} esaminate")
    if senza_groq:
        log.warning(f"  {senza_groq} lasciate invariate: Groq non ha risposto "
                    f"(chiave assente, quota esaurita o rate limit)")
    if senza_testo:
        log.warning(f"  {senza_testo} senza testo recuperabile dal portale: "
                    f"lasciate com'erano, o azzerate se l'importo era stato "
                    f"dedotto senza testo")
    if errori:
        log.warning(f"  {errori} fallite per errore")
    restanti = max(len(candidate) - max_atti, 0)
    if restanti:
        log.info(f"  {restanti} ancora da fare: rilancia il workflow")

    if esiti and not rielaborate:
        log.error("Nessuna spesa rielaborata: il run non è servito a niente. "
                  "Se il motivo è Groq, controlla il secret GROQ_API_KEY e la "
                  "quota su console.groq.com prima di rilanciare.")
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-atti", type=int, default=300,
                        help="Massimo numero di spese da elaborare in questo run")
    parser.add_argument("--anno-min", type=int, default=2021,
                        help="Non risalire oltre quest'anno (archivio del "
                             "portale: da maggio 2021)")
    parser.add_argument("--solo-censimento", action="store_true",
                        help="Solo scansione e censimento, nessuna elaborazione")
    parser.add_argument("--riestrai-regex", action="store_true",
                        help="Non scansiona il portale: rielabora con Groq le "
                             "spese archiviate con estrazione regex")
    parser.add_argument("--riestrai-tutto", action="store_true",
                        help="Rielabora TUTTE le spese con schema obsoleto "
                             "(nuovi campi: importi da tabella, beneficiari "
                             "multipli, spese pluriennali)")
    parser.add_argument("--riestrai-incerti", action="store_true",
                        help="Rielabora solo le spese con l'importo marcato "
                             "dubbio: sono quelle che il sito mostra già come "
                             "«da verificare»")
    args = parser.parse_args()

    # Sceglie i modelli Groq ancora disponibili e avvisa se non ce ne sono:
    # rielaborare centinaia di atti con Groq rotto vuol dire rifarli a regex
    if not args.solo_censimento:
        verifica_groq()

    if args.riestrai_regex or args.riestrai_tutto or args.riestrai_incerti:
        quali = ("importi incerti" if args.riestrai_incerti
                 else "TUTTE le spese obsolete" if args.riestrai_tutto
                 else "solo regex")
        log.info(f"MODALITÀ RIESTRAZIONE ({quali})")
        portale.init_sessione()
        # L'esito conta: se non ha rielaborato niente il workflow deve
        # diventare rosso, non chiudere in silenzio.
        return riestrai_regex(args.max_atti, tutte=args.riestrai_tutto,
                              incerti=args.riestrai_incerti)

    log.info("=" * 60)
    log.info("OPENSPESE — BACKFILL STORICO v3 (archivio completo albo)")
    log.info(f"max-atti={args.max_atti}  anno-min={args.anno_min}  "
             f"solo-censimento={args.solo_censimento}")
    log.info("=" * 60)

    portale.init_sessione()
    archivio = carica_archivio()
    note = chiavi_note(archivio)

    # 1. Scansione archivio di tutte le sorgenti
    candidate: list[dict] = []
    viste: set[tuple] = set()
    for nome, url_pagina in SORGENTI:
        log.info(f"=== Scansione archivio {nome!r} ===")
        righe = portale.ricerca_archivio(url_pagina, anno_da=args.anno_min)
        censimento_righe(nome, righe)
        for r in righe:
            chiave = (r["numero_raw"], r["oggetto"])
            if not portale.e_spesa(r["tipo"], r.get("oggetto", "")):
                continue
            if portale.estrai_anno(r) < args.anno_min:
                continue
            if chiave in note or chiave in viste:
                continue
            viste.add(chiave)
            r["fonte"] = "storico"
            candidate.append(r)

    candidate.sort(key=lambda r: (r.get("data_inizio") or "", r.get("numero_raw") or ""),
                   reverse=True)
    log.info(f"Spese nuove da elaborare (tutte le sorgenti): {len(candidate)}")

    if args.solo_censimento:
        log.info("Solo censimento: nessuna elaborazione. Fine.")
        return

    # 2. Elaborazione a blocchi
    nuove: list[dict] = []
    elaborate = 0
    for atto in candidate[:args.max_atti]:
        elaborate += 1
        log.info(f"[{elaborate}/{min(args.max_atti, len(candidate))}] "
                 f"{atto['tipo']} {atto['numero_raw']} — {atto['oggetto'][:60]}")
        try:
            spesa = elabora_spesa(atto)
            nuove.append(spesa)
        except Exception as e:
            log.error(f"  Elaborazione fallita, salto: {e}")
        # Salvataggio incrementale ogni 25 atti: nulla si perde
        if len(nuove) and len(nuove) % 25 == 0:
            salva(nuove + archivio, nuove)
        time.sleep(1)

    if nuove:
        salva(nuove + archivio, nuove)

    log.info("=" * 60)
    log.info(f"Backfill: {elaborate} spese elaborate in questo run.")
    if len(candidate) > args.max_atti:
        log.info(f"ARCHIVIO NON ESAURITO: restano {len(candidate) - args.max_atti} "
                 f"spese. Rilancia il workflow.")
    else:
        log.info("ARCHIVIO ESAURITO fino ad anno-min. Backfill completo.")
    log.info("=" * 60)


if __name__ == "__main__":
    sys.exit(main() or 0)
