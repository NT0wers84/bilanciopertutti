"""
scraper.py — Conti in chiaro — Pieve Emanuele: aggiornamento giornaliero.

Flusso:
  1. Scarica l'albo pretorio corrente (papca-ap) e filtra le spese
     (DETERMINAZIONE CONTABILE, LIQUIDAZIONE)
  2. Per ogni atto nuovo: dettaglio → PDF → testo → estrazione Groq
  3. Aggiorna data/spese.json e scrive data/nuove_spese.json

Eseguito da GitHub Actions (workflow aggiornamento.yml).
"""

import json
import time
import logging
from pathlib import Path
from datetime import datetime

import portale
from estrattore import (estrai_dati, categoria_da_settore, verifica_groq,
                        e_non_beneficiario)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

DATA_DIR = Path("data")
SPESE_JSON = DATA_DIR / "spese.json"
NUOVE_JSON = DATA_DIR / "nuove_spese.json"


def carica_archivio() -> list[dict]:
    # Un archivio illeggibile ferma il run. Ripartire da una lista vuota
    # voleva dire salvare come archivio i soli atti nuovi del giorno e
    # pubblicare uno storico troncato: meglio un workflow rosso.
    if not SPESE_JSON.exists():
        return []
    try:
        archivio = json.loads(SPESE_JSON.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise RuntimeError(f"{SPESE_JSON} illeggibile ({e}): run interrotto, "
                           f"ripristina il file da git") from e
    if not isinstance(archivio, list):
        raise RuntimeError(f"{SPESE_JSON} non contiene un elenco di atti")
    return archivio


def marca_qualita(archivio: list[dict]) -> None:
    """Segnali che il sito usa per non trarre in inganno chi legge.

    - beneficiario_generico: «Fornitori diversi», l'erario… non sono
      destinatari reali e vanno tenuti fuori dalla classifica dei beneficiari.
    - atti_gemelli: atti con stesso importo e oggetto, possibili doppi conteggi.

    Prima li calcolava solo normalizza.py, lanciato a mano: gli atti arrivati
    nel frattempo restavano senza segnale. Qui si ricalcolano su tutto
    l'archivio a ogni salvataggio. Il nome del beneficiario non viene toccato.
    """
    # Import qui e non in testa: normalizza.py configura il logging al
    # caricamento e toglierebbe data e livello dai log del run.
    from normalizza import marca_possibili_duplicati
    for s in archivio:
        nome = (s.get("beneficiario") or "").strip()
        s["beneficiario_generico"] = bool(nome) and e_non_beneficiario(nome)
    log_norm = logging.getLogger("normalizza")
    livello = log_norm.level
    log_norm.setLevel(logging.WARNING)     # l'elenco dei gemelli è per l'uso manuale
    try:
        marca_possibili_duplicati(archivio)
    finally:
        log_norm.setLevel(livello)


def chiavi_note(archivio: list[dict]) -> set[tuple]:
    return {(s.get("numero_raw", ""), s.get("oggetto", "")) for s in archivio}


def elabora_spesa(atto: dict) -> dict:
    """Atto grezzo dal portale → record spesa completo."""
    id_atto = portale.genera_id(atto)
    testo = portale.estrai_testo_atto(atto, id_cache=id_atto)
    dati = estrai_dati(testo, atto.get("oggetto", ""), atto.get("tipo", ""))

    # La scheda dell'albo porta la classificazione fatta dal Comune. Dove il
    # settore proponente è inequivocabile vale più della lettura automatica:
    # un atto emesso dalla Polizia Locale non è "amministrazione generale",
    # per quanto il testo possa parlare di impegni e capitoli.
    meta = atto.get("metadati") or {}
    categoria = dati["categoria"]
    da_settore = categoria_da_settore(meta.get("proponente", ""))
    if da_settore and da_settore != categoria:
        log.info(f"  categoria dal settore «{meta['proponente'][:40]}»: "
                 f"{categoria} → {da_settore}")
        categoria = da_settore

    return {
        "id": id_atto,
        "numero_raw": atto.get("numero_raw", ""),
        "numero": portale.estrai_numero(atto.get("numero_raw", "")),
        "anno": portale.estrai_anno(atto),
        "tipo_atto": dati["tipo_atto"],
        "data_pubblicazione": atto.get("data_inizio"),
        "oggetto": atto.get("oggetto", ""),
        "beneficiario": dati["beneficiario"],
        "n_beneficiari": dati.get("n_beneficiari", 1),
        "beneficiari_dettaglio": dati.get("beneficiari_dettaglio"),
        "importo_euro": dati["importo_euro"],
        "importo_testuale": dati.get("importo_testuale"),
        # Con quale regola è stato letto l'importo e se quella regola era
        # conclusiva: il sito ne ricava l'avviso «da verificare», il backfill
        # sceglie da qui gli atti da rileggere. Senza questi due campi una
        # cifra incerta arrivava online come se fosse sicura.
        "regola_importo": dati.get("regola_importo"),
        "importo_incerto": dati.get("importo_incerto"),
        "testo_disponibile": dati.get("testo_disponibile"),
        "importo_e_pluriennale": dati.get("importo_e_pluriennale", False),
        "durata_anni": dati.get("durata_anni"),
        "importo_primo_anno": dati.get("importo_primo_anno"),
        "iva_inclusa": dati.get("iva_inclusa"),
        "cig": dati["cig"],
        "e_rimodulazione": dati.get("e_rimodulazione", False),
        "categoria": categoria,
        "categoria_da_settore": bool(da_settore),
        "proponente": meta.get("proponente"),
        "classifica": meta.get("classifica"),
        "dirigente": meta.get("dirigente"),
        # Quando l'atto smette di essere consultabile sul portale: per le
        # liquidazioni sono quindici giorni, e finora il sito lo stimava.
        "pubblicato_fino_al": meta.get("pubblicato_fino_al"),
        "missione_bdap": dati["missione_bdap"],
        "capitolo_bilancio": dati["capitolo_bilancio"],
        "descrizione_sintetica": dati["descrizione_sintetica"],
        "url_atto": portale.url_display_stabile(atto.get("url_dettaglio", "")),
        "estrazione": dati["estrazione"],
        "versione_estrazione": 4,   # allineata a backfill.VERSIONE_ESTRAZIONE
        "caratteri_testo": len(testo),
        "fonte": atto.get("fonte", "albo"),
        "data_elaborazione": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def salva(archivio: list[dict], nuove: list[dict]) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    marca_qualita(archivio)
    archivio_ordinato = sorted(
        archivio,
        key=lambda s: (s.get("data_pubblicazione") or "", s.get("numero_raw") or ""),
        reverse=True,
    )
    SPESE_JSON.write_text(
        json.dumps(archivio_ordinato, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    NUOVE_JSON.write_text(
        json.dumps(nuove, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    log.info(f"Archivio: {len(archivio)} spese totali — nuove oggi: {len(nuove)}")


def main():
    log.info("=" * 60)
    log.info("OPENSPESE — Comune di Pieve Emanuele — run giornaliero")
    log.info("=" * 60)

    portale.init_sessione()

    archivio = carica_archivio()
    note = chiavi_note(archivio)

    # 1. Albo corrente
    righe = portale.scrape_griglia(portale.ALBO_URL, atti_noti=note)
    # L'albo corrente non è mai vuoto: zero righe vuol dire che la lettura è
    # fallita (errore HTTP sulla prima pagina, pagina di manutenzione senza
    # tabella). Prima il run finiva verde e il sito mostrava una data di
    # aggiornamento nuova senza che l'albo fosse stato letto. Le liquidazioni
    # restano online quindici giorni: un guasto silenzioso le fa perdere.
    if not righe:
        raise RuntimeError("Albo pretorio: nessun atto letto. Portale "
                           "irraggiungibile o pagina cambiata: run interrotto.")

    # 2. Solo spese, solo nuove, dedup interno (il portale pubblica doppioni)
    viste: set[tuple] = set()
    nuove_righe = []
    for r in righe:
        chiave = (r["numero_raw"], r["oggetto"])
        if not portale.e_spesa(r["tipo"], r.get("oggetto", "")):
            continue
        if chiave in note or chiave in viste:
            continue
        viste.add(chiave)
        nuove_righe.append(r)

    log.info(f"Spese nuove da elaborare: {len(nuove_righe)}")
    # Si controlla ogni giorno, anche senza spese nuove: un guasto di Groq va
    # scoperto subito, non il giorno in cui ci sono atti da leggere.
    verifica_groq()
    if not nuove_righe:
        salva(archivio, [])
        return

    # 3. Elaborazione completa
    nuove_spese = []
    for i, atto in enumerate(nuove_righe, 1):
        log.info(f"[{i}/{len(nuove_righe)}] {atto['tipo']} {atto['numero_raw']} — {atto['oggetto'][:60]}")
        try:
            spesa = elabora_spesa(atto)
            nuove_spese.append(spesa)
            log.info(f"  → {spesa['beneficiario'] or '?'} | "
                     f"{spesa['importo_euro'] if spesa['importo_euro'] is not None else '?'} € | "
                     f"{spesa['categoria']}")
        except Exception as e:
            log.error(f"  Elaborazione fallita, salto l'atto: {e}")
        time.sleep(1)

    salva(nuove_spese + archivio, nuove_spese)
    log.info("Fine run giornaliero.")


if __name__ == "__main__":
    main()
