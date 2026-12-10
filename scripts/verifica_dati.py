"""
verifica_dati.py — Controllo di integrità prima della pubblicazione.

Impedisce che finiscano online file JSON rotti (tipicamente con i
marcatori di conflitto Git lasciati da un merge non risolto: il sito
smette di caricare i dati e continua a mostrare la versione in cache).

Esce con codice 1 se qualcosa non va: il workflow si ferma.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

FILE_DATI = [
    Path("data/spese.json"),
    Path("docs/data/spese.json"),
    Path("docs/data/meta.json"),
    Path("docs/data/bilanci.json"),
    Path("docs/data/confronti.json"),
    Path("data/confronti.json"),
]
MARCATORI = ("<<<<<<< ", "=======\n", ">>>>>>> ")

# Archivi che non devono mai restringersi di colpo. Un file valido ma con
# pochi atti passava il controllo: un archivio danneggiato e ricostruito da
# zero sarebbe finito online come storico troncato.
ARCHIVI = [Path("data/spese.json"), Path("docs/data/spese.json")]
CALO_MASSIMO = 0.10     # oltre il 10% in meno rispetto all'ultimo commit: stop


def _conteggio_su_git(percorso: Path) -> int | None:
    """Quanti atti c'erano nell'ultimo commit (None se non si può sapere)."""
    try:
        r = subprocess.run(["git", "show", f"HEAD:{percorso.as_posix()}"],
                           capture_output=True, text=True, check=True)
        dati = json.loads(r.stdout)
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError):
        return None
    return len(dati) if isinstance(dati, list) else None


def controlla_calo(percorso: Path, n: int) -> str | None:
    """Errore se l'archivio ha perso troppi atti rispetto all'ultimo commit.

    Le riduzioni volute (ricalcola_importi.py toglie le entrate) si fanno
    passare con CONSENTI_RIDUZIONE=1.
    """
    if percorso not in ARCHIVI or os.environ.get("CONSENTI_RIDUZIONE") == "1":
        return None
    prima = _conteggio_su_git(percorso)
    if not prima or n >= prima * (1 - CALO_MASSIMO):
        return None
    return (f"{percorso}: {n} atti contro {prima} dell'ultimo commit "
            f"(-{prima - n}). Se è voluto rilancia con CONSENTI_RIDUZIONE=1")


def main() -> int:
    errori = []
    for percorso in FILE_DATI:
        if not percorso.exists():
            continue
        testo = percorso.read_text(encoding="utf-8")
        if testo.lstrip().startswith("<<<<<<<") or "\n<<<<<<< " in testo:
            errori.append(f"{percorso}: contiene marcatori di conflitto Git")
            continue
        try:
            dati = json.loads(testo)
        except json.JSONDecodeError as e:
            errori.append(f"{percorso}: JSON non valido ({e})")
            continue
        if isinstance(dati, list) and not dati:
            errori.append(f"{percorso}: elenco vuoto (dati persi?)")
        else:
            n = len(dati) if isinstance(dati, list) else 1
            calo = controlla_calo(percorso, n)
            if calo:
                errori.append(calo)
                continue
            print(f"OK  {percorso} — {n} record")

    if errori:
        print("\nINTEGRITÀ DATI COMPROMESSA:")
        for e in errori:
            print(f"  ✗ {e}")
        print("\nPubblicazione interrotta: controlla i file indicati e rilancia.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
